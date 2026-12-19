"""Room availability and operational occupancy cache workflows."""
from datetime import date, datetime, timedelta
import hashlib
import json
from time import time

from pms.providers.pms_adapters import adapter_type, capabilities
from pms.snapshots.pms_cache_common import encode, timestamp_older
import pms.snapshots.pms_cache_common as pms_cache_common
from pms.pms_config import PMSError
from pms.reporting.pms_daily_history import save_history, save_history_batch

HISTORICAL_AVAILABILITY_REFRESH = 6 * 3600
HISTORICAL_AVAILABILITY_TTL = 7 * 24 * 3600
AVAILABILITY_BATCH_DAYS = 90
RETRYABLE_AVAILABILITY_ERRORS = {"provider_rate_limited", "provider_retry_exhausted"}


class AvailabilityCache:
    def availability_key(self, prop):
        scope = prop.room_availability_service_id or "single_service"
        return f"{self.key(prop, 'rooms')}:availability:{scope}"

    def mews_room_availability(self, prop, start, end, *, allow_stale=False, refresh=False, warm_adjacent=False,
                               cached_only=False, requested_at=None):
        base = self.availability_key(prop)
        key = f"{base}:{start}:{end}"
        existing = self.store.get(key)
        report = json.loads(existing) if existing else None
        if report is None and end - start == timedelta(days=1):
            with self.store.transaction() as cursor:
                saved = cursor.execute("""
                    SELECT payload FROM mews_availability_days WHERE scope = %s AND report_date = %s
                """, (base, start)).fetchone()
            if saved:
                report = saved[0]
        started = pms_cache_common.now()
        today = started.astimezone(prop.timezone).date()
        historical = end < today
        if report:
            reconciled = report["data"]["reconciled_at"]
            age = (started - datetime.fromisoformat(reconciled)).total_seconds()
            satisfies_request = not requested_at or not timestamp_older(reconciled, requested_at)
            if satisfies_request and historical and age <= HISTORICAL_AVAILABILITY_REFRESH:
                return report
            if satisfies_request and not historical and age <= self.fresh_for:
                with self.store.batch() as batch:
                    for entity in ("reservations", "rooms"):
                        batch.get_fields(self.key(prop, entity), ("@changed", "@event"))
                    changes = batch.execute()
                if not any(changed and timestamp_older(reconciled, changed)
                           for versions in changes for changed in versions):
                    return report
        if end - start > timedelta(days=1):
            nightly = self._availability_from_nights(prop, base, start, end, started, requested_at)
            if nightly and nightly["data"]["fresh"]:
                return nightly
            if report is None:
                report = nightly
        if (self.background_reads or cached_only) and not refresh:
            error = self.store.get(key + ":error")
            if not error:
                self.request_availability(base, start, end)
            if report and allow_stale:
                report["data"].update(fresh=False, error=error or "cache_warming")
                return report
            raise PMSError(error or "cache_warming")
        try:
            adapter = self.adapter(prop)
            if warm_adjacent:
                try:
                    adjacent = adapter.room_availability_days(start - timedelta(days=1), end + timedelta(days=1))
                except PMSError as exc:
                    # An adjacent day can lack coverage even if the requested night is available.
                    if not adapter_type(prop.provider).availability_window_missing(exc):
                        raise
                else:
                    self.save_mews_availability_days(prop, start - timedelta(days=1), end + timedelta(days=1),
                                                     adjacent, started)
                    return adjacent[1]
            result = adapter.room_availability(start, end)
        except PMSError as exc:
            if not report or not allow_stale:
                raise
            report["data"].update(fresh=False, error=str(exc))
            return report
        result["data"] = self._availability_metadata(prop, started)
        with self.store.batch() as batch:
            ttl = max(self.ttl, HISTORICAL_AVAILABILITY_TTL) if historical else self.ttl
            batch.set(key, encode(result), ttl_seconds=ttl)
            batch.delete(key + ":error")
            batch.execute()
            if end - start == timedelta(days=1):
                self._persist_availability(batch, base, start, (result,), started)
        if start <= today and end - start == timedelta(days=1):
            save_history(self.store, prop, start, started, {"get_occupancy": result})
        return result

    @staticmethod
    def _persist_availability(batch, base, start, reports, started):
        batch.statements.run("""
            INSERT INTO mews_availability_days(scope, report_date, payload, captured_at)
            SELECT %s, %s::date + ordinality::int - 1, payload, %s
            FROM unnest(%s::jsonb[]) WITH ORDINALITY AS nights(payload, ordinality)
            ON CONFLICT (scope, report_date) DO UPDATE
            SET payload = excluded.payload, captured_at = excluded.captured_at
            WHERE mews_availability_days.captured_at < excluded.captured_at
        """, (base, start, started, [encode(report) for report in reports]))

    def _availability_from_nights(self, prop, base, start, end, started, requested_at):
        days = [start + timedelta(days=offset) for offset in range((end - start).days)]
        with self.store.batch() as batch:
            for day in days:
                batch.get(f"{base}:{day}:{day + timedelta(days=1)}")
            for entity in ("reservations", "rooms"):
                batch.get_fields(self.key(prop, entity), ("@changed", "@event"))
            *values, reservation_changes, room_changes = batch.execute()
            durable = self._durable_availability(batch, base, [day for day, value in zip(days, values) if not value])
        values = [json.loads(value) if value else durable.get(day) for day, value in zip(days, values)]
        if not all(values):
            return None
        nights = values
        basis, scope = nights[0].get("basis"), nights[0].get("scope_label")
        fields = ("booked_room_nights", "usable_room_nights", "unbooked_room_nights")
        if any(
            report.get("basis") != basis or report.get("scope_label") != scope
            or not report["data"].get("complete") or "booked_occupancy_percent" not in report
            or any(field not in report for field in fields)
            for report in nights
        ):
            return None
        timestamps = [datetime.fromisoformat(report["data"]["reconciled_at"]) for report in nights]
        if requested_at and any(timestamp_older(value.isoformat(), requested_at) for value in timestamps):
            return None
        today = started.astimezone(prop.timezone).date()
        changes = [value for value in (*reservation_changes, *room_changes) if value]
        fresh = all(
            (started - timestamp).total_seconds() <= HISTORICAL_AVAILABILITY_REFRESH
            if day + timedelta(days=1) < today else
            (started - timestamp).total_seconds() <= self.fresh_for
            and not any(timestamp_older(timestamp.isoformat(), change) for change in changes)
            for day, timestamp in zip(days, timestamps)
        )
        totals = {field: sum(report[field] for report in nights) for field in fields}
        booked, usable = totals["booked_room_nights"], totals["usable_room_nights"]
        return {
            "basis": basis, "scope_label": scope, "rooms": None, **totals,
            "booked_occupancy_percent": round(100 * booked / usable, 2) if usable else None,
            "by_night": {day.isoformat(): report["booked_occupancy_percent"] for day, report in zip(days, nights)},
            "data": {**self._availability_metadata(prop, min(timestamps)), "fresh": fresh},
        }

    def cached_availability_nights(self, prop, days):
        days = tuple(days)
        base = self.availability_key(prop)
        with self.store.batch() as batch:
            for day in days:
                batch.get(f"{base}:{day}:{day + timedelta(days=1)}")
            values = batch.execute()
            durable = self._durable_availability(batch, base, [day for day, value in zip(days, values) if not value])
        return {**durable, **{day: json.loads(value) for day, value in zip(days, values) if value}}

    @staticmethod
    def _durable_availability(batch, base, days):
        if not days:
            return {}
        return dict(batch.statements.run("""
            SELECT report_date, payload FROM mews_availability_days
            WHERE scope = %s AND report_date = ANY(%s::date[])
        """, (base, days)).fetchall())

    @staticmethod
    def _availability_metadata(prop, started):
        return {"available": True, "complete": True, "fresh": True,
                "reconciled_at": started.isoformat(), "source": adapter_type(prop.provider).availability_source()}

    def save_mews_availability_days(self, prop, start, end, reports, started):
        if len(reports) != (end - start).days:
            raise PMSError("mews_room_availability_dates_incomplete")
        base = self.availability_key(prop)
        today = started.astimezone(prop.timezone).date()
        metadata = self._availability_metadata(prop, started)
        history = []
        with self.store.batch() as batch:
            for offset, report in enumerate(reports):
                day = start + timedelta(days=offset)
                key = f"{base}:{day}:{day + timedelta(days=1)}"
                ttl = max(self.ttl, HISTORICAL_AVAILABILITY_TTL) if day < today else self.ttl
                report["data"] = metadata
                batch.set(key, encode(report), ttl_seconds=ttl)
                batch.delete(key + ":error")
                if day <= today:
                    history.append((day, {"get_occupancy": report}))
            batch.execute()
            self._persist_availability(batch, base, start, reports, started)
        if history:
            save_history_batch(self.store, prop, history, started)

    def backfill_mews_availability(self, prop):
        """Populate one bounded batch of dashboard dates and return its range."""
        if self.http is not None and adapter_type(prop.provider).retry_after(self.http, prop):
            return None
        base = self.availability_key(prop)
        lock_key = base + ":pending:drain"
        with self.store.lock(lock_key, timeout=300, blocking_timeout=3):
            today = pms_cache_common.now().astimezone(prop.timezone).date()
            # Today and adjacent nights also receive the regular event-sensitive refreshes.
            windows = (
                (today, today + timedelta(days=prop.reservation_future_days + 1), max(900, self.fresh_for)),
                (prop.history_from, today, HISTORICAL_AVAILABILITY_REFRESH),
            )
            for first, last, refresh_interval in windows:
                start = first
                while start < last:
                    end = min(start + timedelta(days=AVAILABILITY_BATCH_DAYS), last)
                    checkpoint = f"{base}:backfill:{start}:{end}"
                    if not self.store.exists(checkpoint):
                        started = pms_cache_common.now()
                        try:
                            reports = self.adapter(prop).room_availability_days(start, end)
                            self.save_mews_availability_days(prop, start, end, reports, started)
                        except PMSError:
                            retry_after = adapter_type(prop.provider).retry_after(self.http, prop) if self.http is not None else 0
                            self.store.set(checkpoint, "retry", ttl_seconds=max(60, int(retry_after) + 1))
                            raise
                        self.store.set(checkpoint, "ready", ttl_seconds=refresh_interval)
                        return start, end
                    start = end
        return None

    def request_availability(self, base, start, end, *, manual=False):
        queue = base + ":pending"
        item = f"{start}/{end}"
        request_key = f"{base}:{start}:{end}:requested"
        with self.store.lock(queue + ":enqueue", timeout=5, blocking_timeout=0.1):
            score = self.store.queue_score(queue, item)
            if score is not None and not manual:
                return True
            if score is None and self.store.queue_size(queue) >= 100:
                return False
            with self.store.batch() as batch:
                if manual:
                    batch.lock_keys(queue, request_key)
                    batch.defer()
                batch.put_queue_item(queue, {item: time()}, only_if_absent=True)
                batch.expire(queue, 3600)
                if manual:
                    batch.set(request_key, pms_cache_common.now().isoformat(),
                              ttl_seconds=3600, only_if_absent=True)
                batch.execute()
        return True

    def night_availability_sync_status(self, prop, day):
        base = self.availability_key(prop)
        end = day + timedelta(days=1)
        key = f"{base}:{day}:{end}"
        with self.store.batch() as batch:
            batch.get(key)
            batch.get(key + ":error")
            batch.queue_score(base + ":pending", f"{day}/{end}")
            report, error, score = batch.execute()
        if error == "provider_rate_limited":
            return "rate_limited"
        if score is not None:
            return "queued"
        if error:
            return "failed"
        return "ready" if report else "unavailable"

    def sync_night_availability(self, prop, day):
        base = self.availability_key(prop)
        end = day + timedelta(days=1)
        cached = self.store.get(f"{base}:{day}:{end}")
        if cached and self.night_availability_sync_status(prop, day) == "ready":
            timestamp = datetime.fromisoformat(json.loads(cached)["data"]["reconciled_at"])
            if (pms_cache_common.now() - timestamp).total_seconds() < 60:
                return "ready"
        if not self.request_availability(base, day, end, manual=True):
            raise PMSError("availability_queue_full")
        return self.night_availability_sync_status(prop, day)

    def warm_availability(self, prop):
        if self.http is not None and adapter_type(prop.provider).retry_after(self.http, prop):
            return
        base = self.availability_key(prop)
        queue = base + ":pending"
        with self.store.lock(queue + ":drain", timeout=300, blocking=False) as lease:
            today = pms_cache_common.now().astimezone(prop.timezone).date()
            tomorrow = today + timedelta(days=1)
            due = self.store.queue_items_by_score(queue, "-inf", time(), start=0, num=3)
            items = dict.fromkeys([*due, f"{today}/{tomorrow}"])
            for item in items:
                lease.renew(300)
                start, end = (date.fromisoformat(value) for value in item.split("/"))
                error_key = f"{base}:{start}:{end}:error"
                request_key = f"{base}:{start}:{end}:requested"
                error = self.store.get(error_key)
                requested_at = self.store.get(request_key)
                if error and (error in RETRYABLE_AVAILABILITY_ERRORS or requested_at):
                    delay = max(1, self.store.ttl(error_key))
                    self.store.put_queue_item(queue, {item: time() + delay}, only_if_present=True)
                    continue
                if not error:
                    try:
                        self.mews_room_availability(prop, start, end, refresh=True,
                                                    warm_adjacent=(start, end) == (today, tomorrow),
                                                    requested_at=requested_at)
                    except PMSError as exc:
                        reason = str(exc)
                        delay = max(60, int(adapter_type(prop.provider).retry_after(self.http, prop)) + 1) if (
                            reason == "provider_rate_limited" and self.http is not None) else 60
                        self.store.set(error_key, reason, ttl_seconds=delay)
                        if reason in RETRYABLE_AVAILABILITY_ERRORS:
                            self.store.put_queue_item(queue, {item: time() + delay}, only_if_present=True)
                            return
                with self.store.batch() as batch:
                    batch.lock_keys(queue, request_key)
                    if batch.get(request_key) != requested_at:
                        continue
                    batch.defer()
                    batch.delete_fields(queue, item)
                    batch.delete(request_key)
                    batch.execute()

    def operational_key(self, prop):
        scope = hashlib.sha256(encode(sorted(prop.room_ids)).encode()).hexdigest()[:24]
        return f"{self.key(prop, 'rooms')}:operational:{scope}"

    def operational_occupancy(self, prop, day):
        if not capabilities(prop.provider).operational_occupancy or day != pms_cache_common.now().astimezone(prop.timezone).date():
            raise PMSError("operational_occupancy_requires_current_cloudbeds_date")
        key = self.operational_key(prop)
        cached = self.store.get(key)
        if not cached:
            raise PMSError(self.store.get(key + ":error") or "cache_warming")
        report = json.loads(cached)
        if report["date"] != day.isoformat():
            raise PMSError(self.store.get(key + ":error") or "cache_warming")
        age = (pms_cache_common.now() - datetime.fromisoformat(report["data"]["reconciled_at"])).total_seconds()
        report["data"]["fresh"] = age <= self.fresh_for and not self.store.exists(key + ":error")
        return report

    def refresh_operational_occupancy(self, prop):
        key = self.operational_key(prop)
        started = pms_cache_common.now()
        try:
            adapter = self.adapter(prop)
            adapter.validate_connection()
            report = adapter.operational_occupancy(started.astimezone(prop.timezone).date())
        except (PMSError, TypeError, ValueError, KeyError, AttributeError):
            self.store.set(key + ":error", "operational_occupancy_refresh_failed", ttl_seconds=self.fresh_for)
            raise PMSError("operational_occupancy_refresh_failed") from None
        report["data"] = {"available": True, "complete": report["housekeeping_occupied_rooms"] is not None
                          and report["guests_on_checked_in_reservations"] is not None,
                          "reconciled_at": started.isoformat()}
        with self.store.batch() as batch:
            batch.set(key, encode(report), ttl_seconds=self.ttl)
            batch.delete(key + ":error")
            batch.execute()
