"""Date-scoped dashboard reports independent of reservation stay snapshots."""
import json
from collections import Counter
from datetime import datetime, time, timedelta, timezone

import pms.snapshots.pms_cache_common as pms_cache_common
from pms.snapshots.pms_cache_common import encode, timestamp_older
from pms.pms_config import PMSError
from pms.reporting.pms_daily_history import save_history
from storage.postgres_errors import LeaseBusy


def booking_activity_counts(rows, zone, begin, stop):
    days, created_days, created_statuses = Counter(), Counter(), Counter()
    created_count = modified_count = activity_count = 0
    for row in rows:
        matching_days = set()
        for field in ("created_at", "updated_at"):
            if not row.get(field):
                raise PMSError("reservation_activity_timestamp_missing")
            moment = datetime.fromisoformat(row[field])
            if begin <= moment < stop:
                day = moment.astimezone(zone).date().isoformat()
                matching_days.add(day)
                if field == "created_at":
                    created_count += 1
                    created_days[day] += 1
                    created_statuses[row["status"] or "unspecified"] += 1
                elif row["updated_at"] != row["created_at"]:
                    modified_count += 1
        if matching_days:
            activity_count += 1
            days.update(matching_days)
    return {"count": created_count, "created_count": created_count,
            "modified_count": modified_count, "activity_count": activity_count,
            "activity_by_date": dict(days), "by_date": dict(created_days), "by_status": dict(created_statuses)}


class DashboardReportCache:
    def booking_activity_key(self, prop, start, end):
        return f"{self.key(prop, 'reservations')}:activity:{start}:{end}"

    def booking_activity(self, prop, start, end, *, refresh):
        key = self.booking_activity_key(prop, start, end)
        report = self._saved_dashboard(key)
        if not refresh or report["status"].get("fresh"):
            return report
        try:
            with self.store.lock(key + ":writer", timeout=300, blocking=False) as lease:
                report = self._saved_dashboard(key)
                if report["status"].get("fresh") or report["status"].get("error") != "cache_warming":
                    return report
                started = pms_cache_common.now()
                begin = datetime.combine(start, time.min, prop.timezone).astimezone(timezone.utc)
                stop = min(started, datetime.combine(end, time.min, prop.timezone).astimezone(timezone.utc))
                covered_until = min(end, started.astimezone(prop.timezone).date() + timedelta(days=1))
                if stop <= begin:
                    raise PMSError("booking_activity_unavailable_for_future_dates")
                adapter = self.adapter(prop)
                adapter.validate_connection()
                records = {}
                for page in adapter.fetch_reservation_activity(begin, stop):
                    lease.renew(300)
                    for row in page:
                        if not row.get("created_at") or not row.get("updated_at"):
                            raise PMSError("reservation_activity_timestamp_missing")
                        previous = records.get(row["id"])
                        if previous and previous["updated_at"] and (
                            not row["updated_at"] or timestamp_older(row["updated_at"], previous["updated_at"])
                        ):
                            continue
                        records[row["id"]] = row
                report = {**booking_activity_counts(records.values(), prop.timezone, begin, stop),
                          "status": {"available": True, "complete": covered_until == end, "fresh": True,
                                     "scope": "reservation_creation_or_latest_update",
                                     "coverage_from": start.isoformat(), "coverage_until": covered_until.isoformat(),
                                     "reconciled_at": started.isoformat()}}
                with self.store.batch() as batch:
                    batch.lock_keys(lease.name, key)
                    if batch.get(lease.name) != lease.token:
                        raise PMSError("sync_lease_lost")
                    batch.set(key, encode(report), ttl_seconds=self.ttl)
                    batch.delete(key + ":error")
                if end - start == timedelta(days=1):
                    save_history(self.store, prop, start, started, {"get_booking_activity": report})
                return report
        except LeaseBusy:
            return report
        except PMSError as exc:
            if str(exc) != "sync_lease_lost":
                self.store.set(key + ":error", str(exc), ttl_seconds=60)
            return self._saved_dashboard(key)

    def _dashboard_base(self, prop):
        return f"{self.key(prop, 'reservations')}:dashboard"

    def _saved_dashboard(self, key):
        with self.store.batch() as batch:
            batch.get(key)
            batch.get(key + ":error")
            stored, error = batch.execute()
        if not stored:
            return {"status": {"available": False, "fresh": False, "complete": False,
                               "error": error or "cache_warming"}}
        report = json.loads(stored)
        status = report["status"]
        age = (pms_cache_common.now() - datetime.fromisoformat(status["reconciled_at"])).total_seconds()
        status["fresh"] = age <= self.fresh_for and not error
        if not status["fresh"]:
            status["error"] = error or "cache_warming"
        return report

    def cloudbeds_dashboard(self, prop, day):
        return self._saved_dashboard(f"{self._dashboard_base(prop)}:{day}")

    def warm_cloudbeds_dashboard(self, prop):
        base = self._dashboard_base(prop)
        with self.store.lock(base + ":writer", timeout=300, blocking=False):
            today = pms_cache_common.now().astimezone(prop.timezone).date()
            key = f"{base}:{today}"
            if self._saved_dashboard(key)["status"].get("error") == "cache_warming":
                self._refresh_cloudbeds_dashboard(prop, today, key)

    def _refresh_cloudbeds_dashboard(self, prop, day, key):
        started = pms_cache_common.now()
        try:
            metrics = self.adapter(prop).daily_dashboard(day)
        except PMSError as exc:
            self.store.set(key + ":error", str(exc), ttl_seconds=60)
            return
        report = {
            "date": day.isoformat(),
            "metrics": metrics,
            "status": {"available": True, "complete": True, "fresh": True,
                       "reconciled_at": started.isoformat()},
        }
        with self.store.batch() as batch:
            batch.set(key, encode(report), ttl_seconds=self.ttl)
            batch.delete(key + ":error")
            batch.execute()
