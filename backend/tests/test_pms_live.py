"""Regression tests for the API-only cache and scoped query path."""
import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, call, patch
from zoneinfo import ZoneInfo

import httpx
from postgres_fixture import PostgresTestCase

from pms_adapters import CloudbedsAdapter, MewsAdapter
from pms_cache import PMSCache, encode
from pms_config import PMSError, Property
from pms_daily_history import property_scope, save_history
from pms_privacy import mask_question, redact
from pms_queries import PMSQueries
from pms_worker import reconcile, sync_once


def property_context(key="one", provider="cloudbeds"):
    return Property(key, provider, "100", "Hotel", ZoneInfo("UTC"), frozenset({"user@example.com"}),
                    "TEST_PMS_TOKEN", ("stay",), room_ids=frozenset({"room-a", "room-b"}))


class WorkerRecoveryTests(IsolatedAsyncioTestCase):
    async def test_reconciliation_retries_only_failed_entities_then_resumes_normal_schedule(self):
        prop = property_context(provider="mews")
        entities = ("financial_transactions", "payments")
        failed = ("financial_transactions",)
        service = Mock()
        service.sync.side_effect = [failed, failed, failed, failed, ()]
        sleep = AsyncMock(side_effect=[None, None, None, None, asyncio.CancelledError])
        with patch.dict("os.environ", {"PMS_RECONCILE_SECONDS": "300", "PMS_MEWS_RECONCILE_SECONDS": "600"}), \
                patch("pms_worker.cache", return_value=service), \
                patch("pms_adapter_mews.MewsAdapter.retry_after", side_effect=[25, 0, 0]), \
                patch("pms_worker.asyncio.sleep", sleep):
            with self.assertRaises(asyncio.CancelledError):
                await reconcile(prop, entities)
        self.assertEqual(service.sync.call_args_list, [
            call(prop, entities=entities), call(prop, entities=failed), call(prop, entities=failed),
            call(prop, entities=failed), call(prop, entities=entities),
        ])
        self.assertEqual(sleep.await_args_list, [call(25), call(30), call(60), call(600), call(600)])


def reservation(prop, record_id, version="2026-08-01T00:00:00+00:00", status="confirmed"):
    return {"id": record_id, "property_id": prop.id, "pms": prop.provider, "entity": "reservations",
            "updated_at": version, "status": status, "start": "2026-09-01", "end": "2026-09-03",
            "room_stays": [{"room_id": "room-a", "start": "2026-09-01", "end": "2026-09-03"}]}


class AdapterDouble:
    def __init__(self, prop):
        self.rows = [reservation(prop, "first"), reservation(prop, "second")]
        self.calls = []
        self.fail = False

    def validate_connection(self):
        pass

    def fetch_initial_data(self, entity):
        yield self.rows[:1]
        if self.fail:
            raise PMSError("provider_unavailable")
        yield self.rows[1:]

    def fetch_record(self, entity, record_id):
        self.calls.append(record_id)
        return next((row for row in self.rows if row["id"] == record_id), None)


class CacheTests(PostgresTestCase):
    def setUp(self):
        super().setUp()
        self.prop = property_context()
        self.service = PMSCache(self.store, None)
        self.adapter = AdapterDouble(self.prop)
        self.service.adapter = lambda _: self.adapter
        self.entity = "reservations"

    def test_one_time_sync_reads_all_registered_datasets(self):
        for provider in ("cloudbeds", "mews"):
            with self.subTest(provider=provider):
                prop = property_context(key=provider, provider=provider)
                with patch("pms_worker.cache", return_value=self.service), \
                        patch("pms_worker.properties", return_value={prop.id: prop}), \
                        patch("pms_worker.verify_production_database_roles"), \
                        self.assertLogs("pms_worker", level="INFO") as logs:
                    self.assertTrue(asyncio.run(sync_once(prop.id, force=True)))
                self.assertEqual(set(self.service.status(prop)), {
                    "reservations", "guests", "rooms", "payments", "services",
                    "financial_transactions",
                })
                self.assertEqual(sum("2 records read from PostgreSQL" in line for line in logs.output), 6)

    def test_mews_cache_misses_coalesce_and_retry_until_snapshot_is_published(self):
        prop = property_context(provider="mews")
        self.service.background_reads = True
        self.adapter = AdapterDouble(prop)
        queue = self.service.mews_refresh_queue(prop)
        for _ in range(2):
            with self.assertRaisesRegex(PMSError, "cache_warming"):
                self.service.scan(prop, self.entity, cached_only=True)
        self.assertEqual(self.store.queue_size(queue), 1)
        self.adapter.fail = True
        self.service.drain_mews_refreshes(prop)
        self.assertFalse(self.service.metadata(prop, self.entity)["available"])
        deferred = self.store.queue_score(queue, self.entity)
        self.service.request_mews_refresh(prop, self.entity)
        self.assertEqual(self.store.queue_score(queue, self.entity), deferred)
        self.adapter.fail = False
        self.store.put_queue_item(queue, {self.entity: 0}, only_if_present=True)
        self.service.drain_mews_refreshes(prop)
        meta, pages = self.service.scan(prop, self.entity, cached_only=True)
        self.assertTrue(meta["fresh"])
        self.assertEqual([row["id"] for page in pages for row in page], ["first", "second"])
        self.assertEqual(self.store.queue_size(queue), 0)

    def test_partial_publish_preserves_prior_generation_and_can_recover(self):
        self.service.sync_entity(self.prop, self.entity)
        key = self.service.key(self.prop, self.entity)
        old_value = self.store.get_field(key, "first")
        self.adapter.rows[0] = reservation(self.prop, "first", status="canceled")
        self.adapter.fail = True
        with self.assertRaisesRegex(PMSError, "synchronization_failed"):
            self.service.sync_entity(self.prop, self.entity, force=True)
        self.assertEqual(self.store.get_field(key, "first"), old_value)
        self.assertFalse(self.service.metadata(self.prop, self.entity)["complete"])
        self.adapter.fail = False
        self.service.sync_entity(self.prop, self.entity)
        self.assertTrue(self.service.metadata(self.prop, self.entity)["fresh"])
        self.assertNotEqual(self.store.get_field(key, "first"), old_value)
        self.assertGreater(self.store.ttl(key), 0)

    def test_point_updates_queue_dedup_delete_and_property_scope(self):
        self.service.sync_entity(self.prop, self.entity)
        key = self.service.key(self.prop, self.entity)
        other_key = self.service.key(property_context("two"), self.entity)
        second = self.store.get_field(key, "second")
        self.adapter.rows[0] = reservation(self.prop, "first", status="canceled")
        for _ in range(2):
            self.service.enqueue_event(self.prop, self.entity, "first", "provider-event")
        self.assertFalse(self.service.metadata(self.prop, self.entity)["complete"])
        self.service.drain_events(self.prop)
        self.assertEqual(self.adapter.calls, ["first"])
        self.assertTrue(self.service.metadata(self.prop, self.entity)["complete"])
        self.assertIn("canceled", self.store.get_field(key, "first"))
        self.assertEqual(self.store.get_field(key, "second"), second)
        self.assertFalse(self.store.exists(other_key))
        self.adapter.rows.pop(0)
        self.service.update(self.prop, self.entity, "first", "deletion", event=True)
        self.assertFalse(self.store.has_field(key, "first"))

    def test_out_of_order_provider_version_cannot_replace_record(self):
        self.service.sync_entity(self.prop, self.entity)
        self.adapter.rows[0] = reservation(self.prop, "first", version="2026-07-01T00:00:00+00:00")
        with self.assertRaisesRegex(PMSError, "provider_record_version_regressed"):
            self.service.update(self.prop, self.entity, "first")
        first, _ = self.service.record(self.prop, self.entity, "first")
        self.assertTrue(first["updated_at"].startswith("2026-08"))

    def test_read_detects_a_snapshot_change(self):
        self.service.sync_entity(self.prop, self.entity)
        _, pages = self.service.scan(self.prop, self.entity)
        next(pages)
        self.adapter.rows[0] = {**self.adapter.rows[0], "status": "canceled"}
        self.service.update(self.prop, self.entity, "first")
        with self.assertRaisesRegex(PMSError, "cache_changed_during_read"):
            list(pages)

    def test_unchanged_event_does_not_invalidate_availability(self):
        self.service.sync_entity(self.prop, self.entity)
        key = self.service.key(self.prop, self.entity)
        revision = self.store.get_field(key, "@revision")
        self.service.update(self.prop, self.entity, "first", event=True)
        self.assertEqual(self.store.get_field(key, "@revision"), revision)
        self.assertIsNone(self.store.get_field(key, "@event"))

    def test_full_reconciliation_preserves_revision_until_records_change(self):
        self.service.sync_entity(self.prop, self.entity)
        key = self.service.key(self.prop, self.entity)
        revision = self.store.get_field(key, "@revision")
        self.service.sync_entity(self.prop, self.entity, force=True)
        self.assertEqual(self.store.get_field(key, "@revision"), revision)
        self.adapter.rows.pop()
        self.service.sync_entity(self.prop, self.entity, force=True)
        self.assertNotEqual(self.store.get_field(key, "@revision"), revision)
        self.assertFalse(self.store.has_field(key, "second"))

    def test_daily_count_retries_a_changed_snapshot_without_reusing_partial_rows(self):
        old = reservation(self.prop, "old")
        current = reservation(self.prop, "current")
        metadata = {"coverage_from": "2026-09-01", "coverage_until": "2026-09-03"}

        def interrupted():
            yield [old, old]
            raise PMSError("cache_changed_during_read")

        with patch.object(self.service, "scan", side_effect=[
            (metadata, interrupted()), (metadata, iter([[current]])),
        ]) as scan:
            result = PMSQueries(self.service, self.prop, allow_stale=True).execute(
                "get_arrivals", {"start": "2026-09-01", "end": "2026-09-02"},
            )
        self.assertEqual(result["count"], 1)
        self.assertEqual(scan.call_count, 2)

    def test_occupancy_deduplicates_room_nights_and_model_sample_excludes_ids(self):
        query = PMSQueries(self.service, self.prop)
        args = {"start": "2026-09-01", "end": "2026-09-03"}
        occupancy = query.execute("get_occupancy", args)
        self.assertEqual(occupancy["booked_room_nights"], 2)
        self.assertEqual(occupancy["booked_occupancy_percent"], 50)
        rows = query.execute("get_reservations", args)
        self.assertEqual(rows["count"], 2)
        self.assertEqual(rows["by_status"], {"confirmed": 2})
        self.assertEqual(rows["average_scheduled_stay_nights"], 2)
        self.assertNotIn("id", rows["sample"][0])
        self.assertTrue(rows["data"]["complete"])

    def test_dashboard_report_uses_last_snapshot_with_freshness_warning(self):
        self.service.sync_entity(self.prop, self.entity)
        self.service.enqueue_event(self.prop, self.entity, "first", "pending-event")
        query = PMSQueries(self.service, self.prop, allow_stale=True)
        report = query.execute("get_arrivals", {"start": "2026-09-01", "end": "2026-09-02"})
        self.assertEqual(report["count"], 2)
        self.assertFalse(report["data"]["fresh"])
        self.assertFalse(report["data"]["complete"])

    def test_background_read_does_not_fetch_cold_reservations(self):
        self.service.background_reads = True
        with patch.object(self.adapter, "fetch_initial_data") as fetch:
            with self.assertRaisesRegex(PMSError, "cache_warming"):
                self.service.scan(self.prop, self.entity, allow_stale=True)
            fetch.assert_not_called()
        self.service.sync_entity(self.prop, self.entity)
        self.assertEqual(len(list(self.service.scan(self.prop, self.entity, allow_stale=True)[1])), 1)

    def test_background_worker_warms_mews_availability_after_cache_miss_and_event(self):
        self.service.background_reads = True
        prop = replace(self.prop, provider="mews")
        today = datetime.now(prop.timezone).date()
        tomorrow = today + timedelta(days=1)
        def daily_reports(*_):
            return [{"rooms": 9}, {"rooms": 10}, {"rooms": 11}]

        with patch.object(self.adapter, "room_availability_days", create=True, side_effect=daily_reports) as fetch:
            for _ in range(2):
                with self.assertRaisesRegex(PMSError, "cache_warming"):
                    self.service.mews_room_availability(prop, today, tomorrow)
            fetch.assert_not_called()
            self.service.warm_availability(prop)
            report = self.service.mews_room_availability(prop, today, tomorrow)
            self.assertEqual(report["rooms"], 10)
            fetch.assert_called_once_with(today - timedelta(days=1), tomorrow + timedelta(days=1))
            self.assertEqual(self.service.mews_room_availability(prop, tomorrow, tomorrow + timedelta(days=1))["rooms"], 11)
            event_at = datetime.fromisoformat(report["data"]["reconciled_at"]) + timedelta(microseconds=1)
            self.store.set_fields(self.service.key(prop, "reservations"), "@event",
                            event_at.isoformat())
            stale = self.service.mews_room_availability(prop, today, tomorrow, allow_stale=True)
            self.assertFalse(stale["data"]["fresh"])
            self.service.warm_availability(prop)
            self.assertEqual(fetch.call_count, 2)

    def test_mews_availability_backfill_populates_every_night_without_individual_reads(self):
        today = datetime.now(self.prop.timezone).date()
        prop = replace(self.prop, provider="mews", history_from=today - timedelta(days=3),
                       reservation_future_days=2)
        self.service.background_reads = True

        def daily_reports(start, end):
            return [{"rooms": 10, "booked_room_nights": offset} for offset in range((end - start).days)]

        with patch.object(self.adapter, "room_availability_days", create=True, side_effect=daily_reports) as fetch:
            self.assertEqual(self.service.backfill_mews_availability(prop), (today, today + timedelta(days=3)))
            self.assertEqual(self.service.backfill_mews_availability(prop), (prop.history_from, today))
            self.assertIsNone(self.service.backfill_mews_availability(prop))
            for offset in range(6):
                day = prop.history_from + timedelta(days=offset)
                report = self.service.mews_room_availability(prop, day, day + timedelta(days=1), cached_only=True)
                self.assertEqual(report["booked_room_nights"], offset % 3)
                self.assertTrue(report["data"]["fresh"])
            self.assertEqual(fetch.call_count, 2)

    def test_mews_range_uses_cached_nights_and_queues_refresh_after_change(self):
        prop = property_context(provider="mews")
        self.service.background_reads = True
        now = datetime.now(prop.timezone)
        start = now.date()
        end = start + timedelta(days=2)
        reports = [MewsAdapter._availability_report("Rooms", [values]) for values in [(4, 2, 3), (1, 3, 3)]]
        self.service.save_mews_availability_days(prop, start, end, reports, now)
        with patch.object(self.adapter, "room_availability", create=True) as fetch:
            report = self.service.mews_room_availability(prop, start, end)
            self.assertEqual(report["booked_occupancy_percent"], 100)
            self.assertEqual(report["unbooked_room_nights"], 2)
            self.assertEqual(list(report["by_night"].values()), [200, 33.33])
            self.assertTrue(report["data"]["fresh"])
            base = self.service.availability_key(prop)
            queue = base + ":pending"
            item = f"{start}/{end}"
            self.assertIsNone(self.store.queue_score(queue, item))
            self.store.set_fields(self.service.key(prop, self.entity), "@event", (now + timedelta(seconds=1)).isoformat())
            stale = self.service.mews_room_availability(prop, start, end, allow_stale=True)
            self.assertFalse(stale["data"]["fresh"])
            self.assertIsNotNone(self.store.queue_score(queue, item))
            fetch.assert_not_called()

    def test_mews_outlook_returns_saved_nights_when_range_is_incomplete(self):
        from routes.pms import occupancy_pacing

        prop = replace(self.prop, provider="mews", room_ids=frozenset())
        self.service.background_reads = True
        now = datetime.now(prop.timezone)
        day = now.date()
        report = MewsAdapter._availability_report("Rooms", [(7, 10, 10)])
        self.service.save_mews_availability_days(prop, day, day + timedelta(days=1), [report], now)
        with (patch("routes.pms.cache", return_value=self.service),
              patch("routes.pms.authorized_property", return_value=prop),
              patch.object(self.adapter, "room_availability", create=True) as fetch):
            outlook = occupancy_pacing(prop.id, day, {})
        self.assertFalse(outlook["fresh"])
        self.assertEqual(outlook["points"][0]["occupancy"], 70)
        self.assertIsNone(outlook["points"][1]["occupancy"])
        fetch.assert_not_called()

    def test_mews_saved_record_can_be_read_while_background_refresh_is_queued(self):
        prop = property_context(provider="mews")
        self.service.background_reads = True
        self.adapter = AdapterDouble(prop)
        self.service.sync_entity(prop, self.entity)
        key = self.service.key(prop, self.entity)
        old_time = datetime.now(prop.timezone) - timedelta(hours=1)
        self.store.set_fields(key, "@snapshot", encode({"reconciled_at": old_time.isoformat(), "provider": prop.provider}))
        row, status = self.service.record(prop, self.entity, "first", allow_stale=True)
        self.assertEqual(row["id"], "first")
        self.assertFalse(status["fresh"])
        self.assertEqual(self.adapter.calls, [])
        self.assertIsNotNone(self.store.queue_score(self.service.mews_refresh_queue(prop), self.entity))

    def test_mews_rate_limited_availability_stays_queued_until_retried(self):
        self.service.background_reads = True
        prop = replace(self.prop, provider="mews")
        today = datetime.now(prop.timezone).date()
        night = today - timedelta(days=2)
        end = night + timedelta(days=1)
        base = self.service.availability_key(prop)
        queue, item = base + ":pending", f"{night}/{end}"
        self.service.request_availability(base, night, end)
        with (
            patch.object(self.adapter, "room_availability", create=True,
                         side_effect=[PMSError("provider_rate_limited"), {"rooms": 10}]) as fetch,
            patch.object(self.adapter, "room_availability_days", create=True, return_value=[{}, {}, {}]),
        ):
            self.service.warm_availability(prop)
            self.assertIsNotNone(self.store.queue_score(queue, item))
            self.service.warm_availability(prop)
            fetch.assert_called_once_with(night, end)
            self.assertIsNotNone(self.store.queue_score(queue, item))
            self.store.delete(f"{base}:{night}:{end}:error")
            self.store.put_queue_item(queue, {item: 0}, only_if_present=True)
            self.service.warm_availability(prop)
            self.assertEqual(self.service.mews_room_availability(prop, night, end)["rooms"], 10)
            self.assertIsNone(self.store.queue_score(queue, item))

    def test_mews_availability_retries_exact_day_when_provider_rejects_adjacent_days(self):
        prop = replace(self.prop, provider="mews")
        today = datetime.now(prop.timezone).date()
        tomorrow = today + timedelta(days=1)
        with patch.object(self.adapter, "room_availability_days", create=True,
                          side_effect=PMSError("provider_http_400")), \
                patch.object(self.adapter, "room_availability", create=True,
                             return_value={"rooms": 10}) as fetch:
            report = self.service.mews_room_availability(prop, today, tomorrow, refresh=True, warm_adjacent=True)
        fetch.assert_called_once_with(today, tomorrow)
        self.assertTrue(report["data"]["fresh"])

    def test_booking_activity_uses_creation_date_and_discloses_stay_coverage(self):
        self.adapter.rows[0]["created_at"] = "2026-09-01T10:00:00+00:00"
        query = PMSQueries(self.service, self.prop)
        result = query.execute("get_booking_activity", {"start": "2026-09-01", "end": "2026-09-02"})
        self.assertEqual(result["by_date"], {"2026-09-01": 1})
        self.assertEqual(result["by_status"], {"confirmed": 1})
        self.assertFalse(result["data"]["complete"])

    def test_cache_loss_rebuild_and_point_miss(self):
        self.service.sync_entity(self.prop, self.entity)
        self.store.delete(self.service.key(self.prop, self.entity))
        result, metadata = self.service.record(self.prop, self.entity, "first")
        self.assertEqual(result["id"], "first")
        self.assertEqual(metadata["scope"], "single_record")
        self.assertFalse(self.service.metadata(self.prop, self.entity)["complete"])
        self.assertTrue(self.service.scan(self.prop, self.entity)[0]["complete"])

    def test_poll_recovers_missed_creation_and_cancellation_after_worker_restart(self):
        self.service.sync_entity(self.prop, self.entity)
        key = self.service.key(self.prop, self.entity)
        recreated = PMSCache(self.store, None)
        recreated.adapter = self.service.adapter
        original = self.store.get_field(key, "first")
        revision = self.store.get_field(key, "@revision")
        rows = [reservation(self.prop, "first", "2026-08-02T00:00:00Z", "canceled"),
                reservation(self.prop, "new")]

        def interrupted(entity, start, end):
            yield rows[:1]
            raise PMSError("provider_unavailable")

        self.adapter.fetch_incremental_updates = interrupted
        with self.assertRaisesRegex(PMSError, "incremental_poll_failed"):
            recreated.poll_entity(self.prop, self.entity)
        self.assertIsNone(self.store.get_field(key, "@polled_through"))
        self.adapter.fetch_incremental_updates = lambda *args: iter([rows])
        recreated.poll_entity(self.prop, self.entity)
        self.assertIsNotNone(self.store.get_field(key, "@polled_through"))
        self.assertIn("canceled", self.store.get_field(key, "first"))
        self.assertTrue(self.store.has_field(key, "new"))
        self.assertTrue(recreated.metadata(self.prop, self.entity)["fresh"])
        self.assertGreater(self.store.ttl(key), 0)

    def test_unchanged_mews_poll_preserves_revision_and_refreshes_old_snapshot(self):
        prop = property_context(provider="mews")
        self.service.sync_entity(prop, self.entity)
        key = self.service.key(prop, self.entity)
        revision = self.store.get_field(key, "@revision")
        later = datetime.now(prop.timezone) + timedelta(minutes=20)
        self.store.set_fields(key, "@snapshot", encode({
            **{field: self.service.metadata(prop, self.entity)[field] for field in ("reconciled_at", "provider")},
            "coverage_from": prop.history_from.isoformat(),
            "coverage_until": (later.date() + timedelta(days=prop.reservation_future_days)).isoformat(),
        }))
        self.adapter.fetch_incremental_updates = Mock(return_value=iter([self.adapter.rows]))
        with patch("pms_cache_common.now", return_value=later):
            self.assertFalse(self.service.metadata(prop, self.entity)["fresh"])
            self.assertEqual(self.service.sync(prop, entities=(self.entity,)), ())
            self.assertTrue(self.service.metadata(prop, self.entity)["fresh"])
        self.adapter.fetch_incremental_updates.assert_called_once()
        self.assertEqual(self.store.get_field(key, "@revision"), revision)

    @patch.dict("os.environ", {"TEST_PMS_TOKEN": "test-token", "MEWS_CLIENT_TOKEN": "test-client"})
    def test_mews_reservations_stay_available_through_midnight_and_throttling(self):
        prop = property_context(provider="mews")
        today = datetime.now(prop.timezone).date()
        row = reservation(prop, "first")
        row["created_at"] = "2026-09-01T00:00:00+00:00"
        adapter = MewsAdapter(prop, None)
        adapter.validate_connection = Mock()
        adapter.fetch_initial_data = Mock(return_value=iter([[row]]))
        adapter.fetch_incremental_updates = Mock(side_effect=PMSError("provider_rate_limited"))
        self.service.adapter = lambda _: adapter
        self.service.sync_entity(prop, "reservations")
        key = self.service.key(prop, "reservations")
        self.assertGreater(self.store.ttl(key), 47 * 3600)
        meta = self.service.metadata(prop, "reservations")
        self.assertTrue(self.service.current_coverage(prop, "reservations", meta, today + timedelta(days=1)))
        with patch("pms_cache_common.now", return_value=datetime.now(prop.timezone) + timedelta(days=1)):
            self.assertEqual(self.service.sync(prop, entities=("reservations",)), ("reservations",))
            result = PMSQueries(self.service, prop, allow_stale=True).execute(
                "get_booking_activity", {"start": "2026-09-01", "end": "2026-09-02"},
            )
        self.assertEqual(result["count"], 1)
        self.assertTrue(result["data"]["available"])
        self.assertEqual(result["data"]["error"], "provider_rate_limited")
        adapter.fetch_initial_data.assert_called_once()
        adapter.fetch_incremental_updates.assert_called_once()

    @patch.dict("os.environ", {"TEST_PMS_TOKEN": "fake", "MEWS_CLIENT_TOKEN": "fake-client"})
    def test_mews_revenue_poll_keeps_prior_total_when_a_later_page_fails(self):
        prop = property_context(provider="mews")
        entity = "financial_transactions"
        adapter = MewsAdapter(prop, None)
        adapter.validate_connection = Mock()
        adapter.fetch_initial_data = Mock(return_value=iter([[{"id": "item", "amount": "10.00"}]]))
        self.service.adapter = lambda _: adapter
        self.service.sync_entity(prop, entity)
        key = self.service.key(prop, entity)
        original = self.store.get_field(key, "item")
        revision = self.store.get_field(key, "@revision")

        def failed_poll(*args):
            yield [{"id": "item", "amount": "20.00"}]
            raise PMSError("provider_rate_limited")

        adapter.fetch_incremental_updates = failed_poll
        with self.assertRaisesRegex(PMSError, "provider_rate_limited"):
            self.service.poll_entity(prop, entity)
        self.assertEqual(self.store.get_field(key, "item"), original)
        self.assertEqual(self.store.get_field(key, "@revision"), revision)

        adapter.fetch_incremental_updates = Mock(return_value=iter([[{"id": "item", "amount": "20.00"}]]))
        self.service.poll_entity(prop, entity)
        self.assertNotEqual(self.store.get_field(key, "item"), original)
        self.assertTrue(self.service.metadata(prop, entity)["complete"])

    def test_dashboard_financial_summary_is_reused_until_records_change(self):
        day = datetime.now(self.prop.timezone).date()
        args = {"start": day.isoformat(), "end": (day + timedelta(days=1)).isoformat()}
        key = self.service.key(self.prop, "payments")
        row = {"day": args["start"], "currency": "USD", "amount": "12"}
        self.store.set_fields(key, mapping={
            "@snapshot": encode({"reconciled_at": datetime.now(self.prop.timezone).isoformat()}),
            "@revision": "first", "payment": encode(row),
        })
        queries = PMSQueries(self.service, self.prop, dashboard=True)
        with patch.object(self.store, "scan_fields", wraps=self.store.scan_fields) as scan_rows:
            for reader in (queries, PMSQueries(self.service, self.prop)):
                result = reader.execute("get_payment_summary", args)
                self.assertEqual(result["totals"], {"USD": "12"})
            scan_rows.assert_called_once()
        self.store.set_fields(key, mapping={"@revision": "second", "payment": encode({**row, "amount": "15"})})
        self.assertEqual(queries.execute("get_payment_summary", args)["totals"], {"USD": "15"})

    def test_daily_reservation_summary_is_shared_across_process_caches_and_rebuilt(self):
        day = datetime.now(self.prop.timezone).date()
        args = {"start": day.isoformat(), "end": (day + timedelta(days=1)).isoformat()}
        self.adapter.rows = [{**self.adapter.rows[0], **args}]
        self.service.sync_entity(self.prop, self.entity)
        reader = PMSCache(self.store, None, background_reads=True)
        dashboard = PMSQueries(reader, self.prop, allow_stale=True, dashboard=True)
        chat = PMSQueries(reader, self.prop, allow_stale=True)
        worker = PMSQueries(self.service, self.prop, allow_stale=True, dashboard=True, warm_daily=True)
        self.assertEqual(dashboard.execute("get_reservations", args)["error"], "summary_refresh_pending")
        self.assertEqual(worker.execute("get_reservations", args)["movements"], {"arrivals": 1, "departures": 0})
        key = reader.key(self.prop, self.entity)
        with patch.object(self.store, "scan_fields", wraps=self.store.scan_fields) as scan_rows:
            self.assertEqual(dashboard.execute("get_reservations", args)["movements"]["arrivals"], 1)
            self.assertEqual(chat.execute("get_arrivals", args)["count"], 1)
            self.store.set_fields(key, mapping={"@revision": "new",
                                          "first": encode({**self.adapter.rows[0], "status": "canceled"})})
            stale = dashboard.execute("get_reservations", args)
            self.assertEqual(stale["movements"]["arrivals"], 1)
            self.assertEqual(stale["data"]["error"], "summary_refresh_pending")
            scan_rows.assert_not_called()

        worker.execute("get_reservations", args)
        self.assertEqual(dashboard.execute("get_reservations", args)["movements"]["arrivals"], 0)

    def test_mews_sync_rebuilds_after_repeated_poll_failure(self):
        prop = property_context(provider="mews")
        adapter = AdapterDouble(prop)
        self.service.adapter = lambda _: adapter
        self.service.sync_entity(prop, self.entity)
        key = self.service.key(prop, self.entity)
        original = self.store.get_field(key, "first")
        adapter.rows[0] = reservation(prop, "first", status="canceled")

        def failed_poll(*args):
            raise PMSError("provider_unavailable")

        adapter.fetch_incremental_updates = failed_poll
        self.service.sync(prop, entities=(self.entity,))
        self.assertEqual(self.store.get_field(key, "first"), original)
        self.assertEqual(self.service.metadata(prop, self.entity)["error"], "incremental_poll_failed")

        self.service.sync(prop, entities=(self.entity,))
        self.assertIn("canceled", self.store.get_field(key, "first"))
        self.assertTrue(self.service.metadata(prop, self.entity)["fresh"])
        self.assertIsNone(self.store.get_field(key, "@polled_through"))

    def test_expired_snapshot_rebuilds_on_read(self):
        self.service.sync_entity(self.prop, self.entity)
        key = self.service.key(self.prop, self.entity)
        self.store.expire(key, 0)
        self.assertFalse(self.service.metadata(self.prop, self.entity)["available"])
        self.assertTrue(self.service.scan(self.prop, self.entity)[0]["fresh"])


class ProviderTests(TestCase):
    @patch.dict("os.environ", {"TEST_PMS_TOKEN": "fake", "MEWS_CLIENT_TOKEN": "fake-client"})
    def test_mews_revenue_poll_reconciles_the_full_property_day(self):
        # The fall clock change makes this property day 25 hours long.
        end = datetime.fromisoformat("2026-10-25T10:00:00+00:00")
        start = end - timedelta(minutes=10)
        prop = replace(property_context(provider="mews"), timezone=ZoneInfo("Europe/Budapest"))
        with httpx.Client() as http:
            adapter = MewsAdapter(prop, http)
            with patch.object(adapter, "pages", side_effect=([], [])) as pages:
                list(adapter.fetch_incremental_updates("financial_transactions", start, end))

        self.assertEqual([call.args for call in pages.call_args_list], [
            ("financial_transactions", {"UpdatedUtc": {"StartUtc": start.isoformat(), "EndUtc": end.isoformat()}}),
            ("financial_transactions", {"ConsumedUtc": {
                "StartUtc": "2026-10-24T22:00:00+00:00", "EndUtc": "2026-10-25T23:00:00+00:00",
            }}),
        ])

    @patch.dict("os.environ", {"TEST_PMS_TOKEN": "fake"})
    def test_cloudbeds_operational_counts_separate_housekeeping_from_checked_in_guests(self):
        prop = property_context()
        booking = {"reservationID": "first", "status": "checked_in", "adults": "3", "children": 0,
                   "startDate": "2026-09-01", "endDate": "2026-09-03"}

        def transport(request):
            if request.url.path.endswith("getReservations"):
                self.assertEqual(request.url.params["status"], "checked_in")
                return httpx.Response(200, json={"success": True, "data": [booking], "total": 1})
            rooms = [{"roomID": room, "roomOccupied": False, "date": "2026-09-01 12:00:00"}
                     for room in prop.room_ids]
            return httpx.Response(200, json={"success": True, "data": rooms})

        with httpx.Client(transport=httpx.MockTransport(transport)) as http:
            report = CloudbedsAdapter(prop, http).operational_occupancy(date(2026, 9, 4))
        self.assertEqual(report["housekeeping_occupied_rooms"], 0)
        self.assertEqual(report["guests_on_checked_in_reservations"], 3)
        self.assertEqual(report["past_checkout_reservations"], 1)

    @patch.dict("os.environ", {"TEST_PMS_TOKEN": "fake", "MEWS_CLIENT_TOKEN": "fake-client"})
    def test_reservation_poll_uses_provider_filters(self):
        requests = []

        def transport(request):
            requests.append(request)
            if request.method == "GET":
                return httpx.Response(200, json={"success": True, "data": []})
            return httpx.Response(200, json={"Reservations": []})

        start = datetime.fromisoformat("2026-08-01T00:00:00Z")
        end = start + timedelta(minutes=5)
        with httpx.Client(transport=httpx.MockTransport(transport)) as http:
            cloudbeds = CloudbedsAdapter(replace(property_context(), timezone=ZoneInfo("Asia/Kolkata")), http)
            mews = MewsAdapter(property_context(provider="mews"), http)
            list(cloudbeds.fetch_incremental_updates("reservations", start, end))
            list(mews.fetch_incremental_updates("reservations", start, end))
        self.assertEqual(requests[0].url.params["propertyID"], "100")
        self.assertEqual(requests[0].url.params["modifiedFrom"], "2026-08-01 05:30:00")
        self.assertEqual(requests[0].url.params["modifiedTo"], "2026-08-01 05:35:00")
        import json
        body = json.loads(requests[1].content)
        self.assertEqual(body["ServiceIds"], ["stay"])
        self.assertEqual(body["UpdatedUtc"], {"StartUtc": start.isoformat(), "EndUtc": end.isoformat()})

    @patch.dict("os.environ", {"TEST_PMS_TOKEN": "fake", "MEWS_CLIENT_TOKEN": "fake-client"})
    def test_mews_guests_request_extent_and_updated_checkpoint(self):
        requests = []

        def transport(request):
            import json
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={"Customers": [{"Id": "guest-1", "Email": "private@example.com"}]})

        with httpx.Client(transport=httpx.MockTransport(transport)) as client:
            adapter = MewsAdapter(property_context(provider="mews"), client)
            self.assertEqual(adapter.fetch_record("guests", "guest-1")["id"], "guest-1")
            self.assertFalse(requests[0]["Extent"]["Addresses"])

    @patch.dict("os.environ", {"TEST_PMS_TOKEN": "fake", "MEWS_CLIENT_TOKEN": "fake-client"})
    def test_mews_discovers_services_only_for_verified_enterprise(self):
        prop = replace(property_context(provider="mews"), service_ids=())
        with httpx.Client() as client:
            adapter = MewsAdapter(prop, client)
            with patch.object(adapter, "call", side_effect=[
                {"Enterprise": {"Id": prop.source_id}},
                {"Services": [{"Id": "stay", "Data": {"Discriminator": "Bookable"}}]},
            ]) as call:
                self.assertEqual(adapter.reservation_service_ids(), ("stay",))
                self.assertEqual(call.call_args.args[1]["ServiceType"], "Bookable")
            wrong = MewsAdapter(prop, client)
            with patch.object(wrong, "call", return_value={"Enterprise": {"Id": "different"}}) as call:
                with self.assertRaisesRegex(PMSError, "mews_enterprise_token_required"):
                    wrong.reservation_service_ids()
                call.assert_called_once()

    @patch.dict("os.environ", {"TEST_PMS_TOKEN": "fake", "MEWS_CLIENT_TOKEN": "fake-client"})
    def test_mews_counts_confirmed_bookings_and_usable_daily_rooms(self):
        prop = replace(property_context(provider="mews"), service_ids=("stay", "other", "hourly"),
                       room_availability_service_id="stay")
        replies = {
            "configuration/get": {"Enterprise": {"Id": prop.source_id}},
            "services/getAll": {"Services": [
                {"Id": "stay", "Name": "Stay", "IsActive": True, "Data": {"Value": {"TimeUnitPeriod": "Day"}}},
                {"Id": "other", "IsActive": True, "Data": {"Value": {"TimeUnitPeriod": "Day"}}},
                {"Id": "hourly", "IsActive": True, "Data": {"Value": {"TimeUnitPeriod": "Hour"}}},
            ]},
            "resourceCategories/getAll": {"ResourceCategories": [
                {"Id": "suite", "ServiceId": "stay", "IsActive": True, "Type": "Suite"},
                {"Id": "bed", "ServiceId": "stay", "IsActive": True, "Type": "Bed"},
            ]},
            "services/getAvailability/2024-01-22": {
                "TimeUnitStartsUtc": ["2026-09-01T00:00:00Z"],
                "ResourceCategoryAvailabilities": [
                    {"ResourceCategoryId": "suite", "Metrics": {
                        "ConfirmedReservations": [2], "UsableResources": [5], "ActiveResources": [6],
                    }},
                    {"ResourceCategoryId": "bed", "Metrics": {}},
                ],
            },
        }
        with httpx.Client() as client:
            adapter = MewsAdapter(prop, client)
            with patch.object(adapter, "call", side_effect=lambda endpoint, _: replies[endpoint]) as call:
                result = adapter.room_availability(datetime(2026, 9, 1).date(), datetime(2026, 9, 2).date())
        self.assertEqual(call.call_args.args[1]["ServiceId"], "stay")
        self.assertEqual(call.call_args_list[2].args[1]["ServiceIds"], ["stay"])
        self.assertEqual(result["scope_label"], "Stay")
        self.assertEqual(result["rooms"], 6)
        self.assertEqual(result["booked_room_nights"], 2)
        self.assertEqual(result["unbooked_room_nights"], 3)
        self.assertEqual(result["booked_occupancy_percent"], 40)

    @patch.dict("os.environ", {"TEST_PMS_TOKEN": "fake", "MEWS_CLIENT_TOKEN": "fake-client"})
    def test_mews_rate_limit_applies_across_adapters(self):
        prop = property_context(provider="mews")
        transport = Mock(return_value=httpx.Response(429, headers={"Retry-After": "30"}))
        with patch.object(MewsAdapter, "_retry_at", {}), httpx.Client(transport=httpx.MockTransport(transport)) as client:
            for _ in range(2):
                with self.assertRaisesRegex(PMSError, "provider_rate_limited"):
                    MewsAdapter(prop, client).validate_connection()
        transport.assert_called_once()

    @patch.dict("os.environ", {"TEST_PMS_TOKEN": "fake", "MEWS_CLIENT_TOKEN": "fake-client"})
    def test_mews_snapshot_retries_the_rate_limited_request(self):
        prop = property_context(provider="mews")
        transport = Mock(side_effect=[
            httpx.Response(429, headers={"Retry-After": "30"}),
            httpx.Response(200, json={"Enterprise": {"Id": prop.source_id}}),
        ])
        with patch("pms_adapter_base.monotonic", side_effect=[0, 0, 0, 30]), \
                patch("pms_adapter_base.sleep") as wait, \
                httpx.Client(transport=httpx.MockTransport(transport)) as client:
            adapter = MewsAdapter(prop, client)
            adapter.retry_rate_limited_pages = True
            adapter.validate_connection()
        wait.assert_called_once_with(30)
        self.assertEqual(transport.call_count, 2)
        self.assertEqual(transport.call_args_list[0].args[0].content,
                         transport.call_args_list[1].args[0].content)

    @patch.dict("os.environ", {"TEST_PMS_TOKEN": "fake"})
    def test_cloudbeds_guest_map_and_accounting_cursor(self):
        requests = []

        def transport(request):
            import json
            if request.url.path.endswith("getGuestList"):
                assert request.url.params.get("propertyIDs") == "100"
                return httpx.Response(200, json={"success": True, "total": 1, "data": {
                    "guest-1": {"guestID": "guest-1", "guestName": "Private Name"},
                }})
            payload = json.loads(request.content)
            requests.append(payload)
            return httpx.Response(200, json={"transactions": [
                {"id": str(len(requests)), "propertyId": "100", "serviceDate": "2026-09-01",
                 "amount": 10.25, "currency": "USD", "externalRelationKind": "PAYMENT"}
            ], "nextPageToken": "cursor-2" if len(requests) == 1 else None})

        with httpx.Client(transport=httpx.MockTransport(transport)) as client:
            prop = property_context()
            adapter = CloudbedsAdapter(replace(prop, history_from=datetime.now(prop.timezone).date()), client)
            guest = next(adapter.fetch_initial_data("guests"))[0]
            self.assertEqual(guest["id"], "guest-1")
            self.assertNotIn("Private Name", str(guest))
            batches = list(adapter.fetch_initial_data("payments"))
        self.assertEqual(requests[1]["pageToken"], "cursor-2")
        self.assertEqual([item["operator"] for item in requests[0]["filters"]["and"]],
                         ["greater_than_or_equal", "less_than_or_equal"])
        self.assertEqual(batches[1][0]["amount"], "10.25")

    def test_cloudbeds_rejects_partially_overlapping_pages(self):
        prop = property_context()
        adapter = CloudbedsAdapter(prop, None)
        adapter.call = Mock(side_effect=[
            {"data": [{"guestID": "one"}, {"guestID": "two"}], "total": 4},
            {"data": [{"guestID": "two"}, {"guestID": "three"}], "total": 4},
        ])
        with self.assertRaisesRegex(PMSError, "cloudbeds_overlapping_pages"):
            list(adapter.fetch_initial_data("guests"))

    def test_reporting_dates_survive_contact_redaction(self):
        self.assertEqual(
            redact("Report for 2026-11-23. Call 415-555-0123 or email private@example.com."),
            "Report for 2026-11-23. Call [redacted] or email [redacted].",
        )
        self.assertEqual(redact("Guest ID 2026-11-23"), "Guest [redacted]")

    def test_reference_is_local_to_backend(self):
        question, refs = mask_question("Look up reservation ID 3141592653. Email: private@example.com")
        self.assertEqual(refs, {"ref_1": ("reservation", "3141592653")})
        self.assertIn("reservation ref_1", question)
        self.assertNotIn("3141592653", question)
        self.assertNotIn("private@example.com", question)

class LiveRouteTests(PostgresTestCase):
    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient

        from main import app, require_user

        self.app = app
        self.client = TestClient(app)
        self.user = {"email": "user@example.com"}
        app.dependency_overrides[require_user] = lambda: self.user
        self.addCleanup(app.dependency_overrides.pop, require_user, None)
        self.prop = property_context()
        self.adapter = AdapterDouble(self.prop)
        self.service = PMSCache(self.store, None)
        self.service.adapter = lambda _: self.adapter

    def test_dashboard_sync_refreshes_only_the_selected_night_and_coalesces_clicks(self):
        prop = replace(self.prop, provider="mews", room_ids=frozenset())
        self.service.background_reads = True
        now = datetime.now(prop.timezone)
        night = now.date() - timedelta(days=3)
        end = night + timedelta(days=1)
        url = f"/hotels/{prop.id}/dashboard/availability-sync"
        payload = {"snapshot_date": night.isoformat()}
        report = {"rooms": 12, "booked_room_nights": 6, "unbooked_room_nights": 6, "booked_occupancy_percent": 50}
        self.service.save_mews_availability_days(prop, night, end, [{**report, "booked_room_nights": 4}],
                                                 now - timedelta(minutes=5))
        with (
            patch("pms_config.properties", return_value={prop.id: prop}),
            patch("routes.pms.cache", return_value=self.service),
            patch.object(self.adapter, "room_availability", create=True, return_value=report) as fetch,
            patch.object(self.adapter, "room_availability_days", create=True, return_value=[{}, {}, {}]),
        ):
            for _ in range(2):
                response = self.client.post(url, json=payload)
                self.assertEqual(response.status_code, 202)
                self.assertEqual(response.json()["status"], "queued")
            fetch.assert_not_called()
            old = self.client.get(f"/hotels/{prop.id}/dashboard", params=payload).json()
            self.assertEqual(old["kpis"]["roomsOccupied"], 4)
            self.assertEqual(old["availabilitySync"], "queued")
            self.service.warm_availability(prop)
            fetch.assert_called_once_with(night, end)
            updated = self.client.get(f"/hotels/{prop.id}/dashboard", params=payload).json()
            self.assertEqual(updated["kpis"]["roomsOccupied"], 6)
            self.assertEqual(updated["availabilitySync"], "ready")
            self.assertEqual(self.client.post(url, json=payload).json()["status"], "ready")

    def test_property_membership_controls_catalog_and_status(self):
        with patch("routes.pms.properties", return_value={self.prop.id: self.prop}), \
                patch("pms_config.properties", return_value={self.prop.id: self.prop}), \
                patch("routes.pms.cache", return_value=self.service):
            self.assertEqual(self.client.get("/hotels").json()[0]["id"], self.prop.id)
            self.assertEqual(self.client.get("/pms/one/cache-status").status_code, 200)
            self.user["email"] = "unrelated@example.com"
            self.assertEqual(self.client.get("/hotels").json(), [])
            self.assertEqual(self.client.get("/pms/one/cache-status").status_code, 404)

    def test_future_dashboard_shows_scheduled_bookings_without_posted_financials(self):
        today = datetime.now(self.prop.timezone).date()
        future = today + timedelta(days=7)
        row = self.adapter.rows[0]
        end = (future + timedelta(days=2)).isoformat()
        row.update(start=future.isoformat(), end=end)
        row["room_stays"][0].update(start=future.isoformat(), end=end)
        with patch("pms_config.properties", return_value={self.prop.id: self.prop}), \
                patch("routes.pms.cache", return_value=self.service):
            response = self.client.get("/hotels/one/dashboard", params={"snapshot_date": future.isoformat()})
        self.assertEqual(response.status_code, 200)
        report = response.json()
        self.assertTrue(report["isFuture"])
        self.assertEqual(report["reportingToday"], today.isoformat())
        self.assertEqual(report["arrivalsToday"], 1)
        self.assertEqual(report["financial"], {})
        actuals = PMSQueries(self.service, self.prop).execute(
            "calculate_revenue", {"start": future.isoformat(), "end": end},
        )
        self.assertEqual(actuals["error"], "posted_financials_unavailable_for_future_dates")

    def test_find_booked_night_links_to_nonzero_dashboard_occupancy(self):
        day = datetime.now(self.prop.timezone).date() - timedelta(days=12)
        end = day + timedelta(days=1)
        booked, canceled = self.adapter.rows
        booked.update(start=day.isoformat(), end=end.isoformat())
        booked["room_stays"][0].update(start=day.isoformat(), end=end.isoformat())
        canceled["status"] = "canceled"
        self.service.sync_entity(self.prop, "reservations")
        self.service.background_reads = True
        with (
            patch("pms_config.properties", return_value={self.prop.id: self.prop}),
            patch("routes.pms.cache", return_value=self.service),
            patch.object(self.service, "adapter") as provider,
        ):
            found = self.client.get(f"/hotels/{self.prop.id}/booked-night")
            self.assertEqual(found.status_code, 200)
            self.assertEqual(found.json()["date"], day.isoformat())
            report = self.client.post("/hotels/dashboard", json={
                "hotel_id": self.prop.id, "snapshot_date": found.json()["date"],
            })
        self.assertEqual(report.status_code, 200)
        self.assertEqual(report.json()["kpis"]["occupancyToday"], 50)
        provider.assert_not_called()

    @patch.dict("os.environ", {"TEST_PMS_TOKEN": "test-token"})
    def test_cloudbeds_dashboard_reads_only_the_current_property_date(self):
        today = datetime.now(self.prop.timezone).date()
        self.service.background_reads = True

        def provider(request):
            self.assertEqual(request.url.path, "/api/v1.2/getDashboard")
            self.assertEqual(request.url.params["propertyID"], self.prop.source_id)
            self.assertEqual(request.url.params["date"], today.isoformat())
            return httpx.Response(200, json={"success": True, "data": {
                "guestsInHouse": 11, "arrivals": "0", "roomsOccupied": 0, "roomBlocks": {"out_of_service": 0},
                "privateField": "discarded",
            }})

        transport = Mock(side_effect=provider)
        url = f"/hotels/{self.prop.id}/dashboard"
        with httpx.Client(transport=httpx.MockTransport(transport)) as http, \
                patch("pms_config.properties", return_value={self.prop.id: self.prop}), \
                patch("routes.pms.cache", return_value=self.service):
            self.service.adapter = lambda prop: CloudbedsAdapter(prop, http)
            for day in (today - timedelta(days=7), today + timedelta(days=7)):
                other = self.client.get(url, params={"snapshot_date": day.isoformat()}).json()
                self.assertNotIn("cloudbedsDashboard", other)
            first = self.client.get(url, params={"snapshot_date": today.isoformat()}).json()
            self.assertEqual(first["cloudbedsDashboard"]["status"]["error"], "cache_warming")
            transport.assert_not_called()

            self.service.warm_cloudbeds_dashboard(self.prop)
            report = self.client.get(url, params={"snapshot_date": today.isoformat()}).json()["cloudbedsDashboard"]
            self.assertEqual(report["date"], today.isoformat())
            self.assertEqual(report["metrics"]["guestsInHouse"], 11)
            self.assertEqual(report["metrics"]["arrivals"], 0)
            self.assertEqual(report["metrics"]["roomsOccupied"], 0)
            self.assertIsNone(report["metrics"]["capacity"])
            self.assertNotIn("privateField", report["metrics"])
            self.service.warm_cloudbeds_dashboard(self.prop)
            transport.assert_called_once()

            key = f"{self.service._dashboard_base(self.prop)}:{today}"
            self.assertGreater(self.store.ttl(key), 0)
            self.store.expire(key, 0)
            expired = self.client.get(url, params={"snapshot_date": today.isoformat()}).json()["cloudbedsDashboard"]
            self.assertEqual(expired["status"]["error"], "cache_warming")
            transport.assert_called_once()

    def test_daily_metrics_are_shared_after_the_snapshot_is_unavailable(self):
        captured = datetime.now(self.prop.timezone)
        day = captured.date() - timedelta(days=1)
        status = {"available": True, "complete": True, "fresh": True}
        save_history(self.store, self.prop, day, captured, {
            "get_reservations": {"data": status, "count": 8,
                                 "movements": {"arrivals": 3, "departures": 2},
                                 "by_status": {"checked_out": 4, "private-provider-field": 4},
                                 "sample": [{"id": "private-reservation"}]},
            "calculate_revenue": {"data": status, "totals": {"USD": "125.00"}},
            "get_booking_activity": {"data": {**status, "complete": False}, "count": 5},
        })
        snapshot_key = self.service.key(self.prop, "reservations")
        self.store.set(snapshot_key, "temporary snapshot", ttl_seconds=60)
        self.store.expire(snapshot_key, 0)
        self.store.purge_expired()
        self.service.background_reads = True
        with patch("pms_config.properties", return_value={self.prop.id: self.prop}), \
                patch("routes.pms.cache", return_value=self.service):
            response = self.client.get(f"/hotels/{self.prop.id}/dashboard", params={"snapshot_date": day.isoformat()})
        self.assertEqual(response.status_code, 200)
        report = response.json()
        self.assertEqual(report["arrivalsToday"], 3)
        self.assertEqual(report["departuresToday"], 2)
        self.assertEqual(report["bookingActivity"]["count"], 5)
        self.assertEqual(report["financial"]["revenue"]["totals"], {"USD": "125.00"})
        self.assertNotIn("cloudbedsDashboard", report)

        args = {"start": day.isoformat(), "end": captured.date().isoformat()}
        chat_query = PMSQueries(self.service, self.prop, allow_stale=True)
        arrivals = chat_query.execute("get_arrivals", args)
        self.assertEqual(arrivals["count"], report["arrivalsToday"])
        self.assertEqual(arrivals["data"]["source"], "daily_history")
        other = replace(self.prop, source_id="different-provider-property")
        self.assertIsNone(PMSQueries(self.service, other).history("get_arrivals", day))
        with self.store.transaction() as cursor:
            cursor.execute("SELECT payload FROM pms_daily_metrics WHERE property_scope = %s AND metric = %s",
                           (property_scope(self.prop), "get_reservations"))
            payload = cursor.fetchone()[0]
        self.assertNotIn("sample", payload)
        self.assertEqual(payload["by_status"], {"checked_out": 4, "unspecified": 4})

    def test_cloudbeds_webhook_authenticates_before_queueing(self):
        prop = replace(self.prop, webhook_env="TEST_WEBHOOK_SECRET")
        payload = {"propertyID_str": prop.source_id, "reservationID": "first",
                   "event": "reservation/status_changed", "timestamp": 12345}
        with patch.dict("os.environ", {"TEST_WEBHOOK_SECRET": "expected"}), \
                patch("routes.pms.properties", return_value={prop.id: prop}), \
                patch("routes.pms.cache", return_value=self.service):
            url = "/webhooks/cloudbeds"
            self.assertEqual(self.client.post(url, json=payload).status_code, 403)
            self.assertFalse(self.service.metadata(prop, "reservations")["pending_events"])
            headers = {"X-PMS-Webhook-Secret": "expected"}
            self.assertEqual(self.client.post(url, json=payload, headers=headers).status_code, 204)
            self.assertEqual(self.service.metadata(prop, "reservations")["pending_events"], 1)
            self.assertEqual(self.adapter.calls, [])
            self.service.drain_events(prop)
            self.assertEqual(self.adapter.calls, ["first"])

    def test_dashboard_socket_notifies_after_committed_reservation_change(self):
        from starlette.websockets import WebSocketDisconnect

        prop = replace(self.prop, webhook_env="TEST_WEBHOOK_SECRET")
        self.service.sync_entity(prop, "reservations")
        day = date(2026, 9, 1)
        path = f"/hotels/{prop.id}/dashboard/live?snapshot_date={day}"
        headers = {"origin": "http://testserver"}
        with (
            patch.dict("os.environ", {"TEST_WEBHOOK_SECRET": "expected"}),
            patch("pms_config.properties", return_value={prop.id: prop}),
            patch("routes.pms.properties", return_value={prop.id: prop}),
            patch("routes.pms_live.require_user", return_value=self.user),
            patch("routes.pms_live.cache", return_value=self.service),
            patch("routes.pms.cache", return_value=self.service),
            patch("routes.pms_live.CHECK_INTERVAL", 0.02),
        ):
            with self.assertRaises(WebSocketDisconnect):
                with self.client.websocket_connect(path, headers={"origin": "https://untrusted.example"}):
                    pass
            with self.assertRaises(WebSocketDisconnect):
                with self.client.websocket_connect(path.replace("/one/", "/other/"), headers=headers):
                    pass
            with self.client.websocket_connect(path, headers=headers) as stream:
                initial = stream.receive_json()["revision"]
                for event_id in (None, "webhook-version"):
                    self.service.enqueue_event(prop, "reservations", "first", event_id)
                self.service.drain_events(prop)
                self.assertEqual(self.adapter.calls, ["first"])
                self.assertEqual(self.service.dashboard_revision(prop, day), initial)

                self.adapter.rows[0]["status"] = "canceled"
                response = self.client.post("/webhooks/cloudbeds", json={
                    "propertyID_str": prop.source_id, "reservationID": "first",
                    "event": "reservation/status_changed", "timestamp": 12345,
                }, headers={"X-PMS-Webhook-Secret": "expected"})
                self.assertEqual(response.status_code, 204)
                self.service.drain_events(prop)
                changed = self.service.dashboard_revision(prop, day)
                self.assertNotEqual(changed, initial)
                self.assertEqual(stream.receive_json(), {"revision": changed})
                report = self.client.get(f"/hotels/{prop.id}/dashboard", params={"snapshot_date": day})
                self.assertEqual(report.status_code, 200)
                self.assertEqual(report.json()["reservationActivity"]["byStatus"]["canceled"], 1)

    def test_mews_service_order_webhook_refreshes_once_per_packet(self):
        prop = replace(self.prop, provider="mews", webhook_env="TEST_WEBHOOK_SECRET")
        event = {"Discriminator": "ServiceOrderUpdated", "Value": {"Id": "first"}}
        body = {"EnterpriseId": prop.source_id, "IntegrationId": "integration", "Events": [event, event]}
        with patch.dict("os.environ", {"TEST_WEBHOOK_SECRET": "expected"}), \
                patch("routes.pms.properties", return_value={prop.id: prop}), \
                patch("routes.pms.cache", return_value=self.service):
            response = self.client.post("/webhooks/mews", json=body,
                                        headers={"X-PMS-Webhook-Secret": "expected"})
        self.assertEqual(response.status_code, 204)
        worker = PMSCache(self.store, None)
        worker.adapter = self.service.adapter
        worker.drain_events(prop)
        self.assertEqual(self.adapter.calls, ["first"])
