"""Populate durable dashboard snapshots for configured historical dates."""
import argparse
from datetime import datetime, time, timedelta, timezone
from math import ceil
from time import sleep

from pms.providers.pms_adapters import adapter_type, capabilities
from pms.snapshots.pms_cache import cache
from pms.snapshots.pms_cache_dashboard import booking_activity_counts
from pms.snapshots.pms_cache_common import now, timestamp_older
from pms.pms_config import PMSError, properties
from pms.reporting.pms_daily_history import HISTORICAL_FIELDS, property_scope, retention_days, save_history_batch
from pms.reporting.pms_queries import PMSQueries
from pms.reporting.pms_query_tools import DateRange


def dates(start, end):
    return (start + timedelta(days=offset) for offset in range((end - start).days))


def midnight(day, zone):
    return datetime.combine(day, time.min, zone).astimezone(timezone.utc)


def latest_records(pages, lease):
    records = {}
    for page in pages:
        lease.renew(300)
        for row in page:
            old = records.get(row["id"])
            if old and old.get("updated_at") and (
                not row.get("updated_at") or timestamp_older(row["updated_at"], old["updated_at"])
            ):
                continue
            records[row["id"]] = row
    return records.values()


def complete_days(store, prop, start, end):
    complete = {}
    with store.transaction() as cursor:
        for metric, day in cursor.execute("""
            SELECT metric, report_date FROM pms_daily_metrics
            WHERE property_scope = %s AND report_date >= %s AND report_date < %s
                AND (payload ->> 'complete')::boolean
        """, (property_scope(prop), start, end)):
            complete.setdefault(metric, set()).add(day)
    return complete


def archive_provider_range(service, prop, start, end, lease, window_days):
    spec = capabilities(prop.provider)
    source = adapter_type(prop.provider)
    adapter = service.adapter(prop)
    query = PMSQueries(service, prop, dashboard=True, cached_only=True, use_history=False)
    complete = complete_days(service.store, prop, start, end)
    errors = {}
    for window_end in (end - timedelta(days=offset) for offset in range(0, (end - start).days, window_days)):
        window_start = max(start, window_end - timedelta(days=window_days))
        for dataset in ("occupancy", "reservations", "booking_activity"):
            missing = [day for day in dates(window_start, window_end) if day not in complete.get(f"get_{dataset}", ())]
            if not missing:
                continue
            first, last = missing[0], missing[-1] + timedelta(days=1)
            lease.renew(300)
            captured = now()
            status = {"available": True, "fresh": True, "complete": True, "reconciled_at": captured.isoformat()}
            try:
                if dataset == "occupancy" and spec.provider_availability and not prop.room_ids:
                    reports = adapter.room_availability_days(first, last)
                    service.save_mews_availability_days(prop, first, last, reports, captured)
                elif dataset == "reservations" and hasattr(source, "fetch_historical_stays"):
                    adapter.validate_connection()
                    records = latest_records(adapter.fetch_historical_stays(
                        midnight(first - timedelta(days=1), prop.timezone), midnight(last, prop.timezone),
                    ), lease)
                    save_history_batch(service.store, prop, (
                        (day, {"get_reservations": query.reservations(
                            "get_reservations", DateRange(start=day, end=day + timedelta(days=1)),
                            snapshot=(status, (records,)),
                        )}) for day in missing
                    ), captured)
                elif dataset == "booking_activity" and source.reservation_activity_supported:
                    adapter.validate_connection()
                    records = latest_records(adapter.fetch_reservation_activity(
                        midnight(first, prop.timezone), midnight(last, prop.timezone),
                    ), lease)
                    save_history_batch(service.store, prop, (
                        (day, {"get_booking_activity": {
                            **booking_activity_counts(records, prop.timezone, midnight(day, prop.timezone),
                                                      midnight(day + timedelta(days=1), prop.timezone)),
                            "data": {**status, "scope": "reservation_creation_or_latest_update"},
                        }}) for day in missing
                    ), captured)
            except PMSError as exc:
                errors[f"{dataset} {first}–{last - timedelta(days=1)}"] = str(exc)
                if str(exc) in {"provider_rate_limited", "provider_http_401", "provider_http_403"}:
                    return errors
    return errors


def archive_history(service, prop, *, provider=False, window_days=30):
    observed = now()
    today = observed.astimezone(prop.timezone).date()
    spec = capabilities(prop.provider)
    history_start = max(min(prop.history_from, prop.history_start("payments"), prop.history_start("financial_transactions")),
                        today - timedelta(days=retention_days()))
    tools = {name for name in HISTORICAL_FIELDS if name not in {"calculate_revenue", "get_payment_summary"}}
    if "financial_transactions" in spec.resources:
        tools.add("calculate_revenue")
    if "payments" in spec.resources:
        tools.add("get_payment_summary")
    query = PMSQueries(service, prop, dashboard=True, allow_stale=True, cached_only=True, use_history=False)
    complete = complete_days(service.store, prop, history_start, today)
    lock_key = service.key(prop, "reservations") + ":history-backfill"
    with service.store.lock(lock_key, timeout=300, blocking=False) as lease:
        for day in dates(history_start, today):
            lease.renew(300)
            window = {"start": day.isoformat(), "end": (day + timedelta(days=1)).isoformat()}
            results = {tool: query.execute(tool, window) for tool in sorted(tools)
                       if day not in complete.get(tool, ())}
            save_history_batch(service.store, prop, ((day, results),), observed, archive_stale=True)
        provider_start = max(prop.history_from, history_start)
        errors = archive_provider_range(service, prop, provider_start, today, lease, window_days) if provider else {}
    days = max(0, (today - history_start).days)
    totals = {tool: {"complete": 0, "partial": 0, "missing": days} for tool in tools}
    with service.store.transaction() as cursor:
        for tool, stored, complete in cursor.execute("""
            SELECT metric, count(*), count(*) FILTER (WHERE (payload ->> 'complete')::boolean)
            FROM pms_daily_metrics
            WHERE property_scope = %s AND report_date >= %s AND report_date < %s AND metric = ANY(%s)
            GROUP BY metric
        """, (property_scope(prop), history_start, today, list(tools))):
            totals[tool] = {"complete": complete, "partial": stored - complete, "missing": days - stored}
    return history_start, today, totals, errors


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--property", required=True)
    parser.add_argument("--provider", action="store_true", help="Also retrieve historical source data where supported")
    parser.add_argument("--window-days", type=int, choices=range(1, 31), default=30,
                        metavar="1..30", help="Maximum span of one provider backfill window")
    args = parser.parse_args()
    prop = properties().get(args.property)
    if prop is None:
        parser.error("unknown configured property")
    service = cache()
    window_days = args.window_days
    for attempt in range(8):
        start, end, totals, errors = archive_history(service, prop, provider=args.provider, window_days=window_days)
        if "provider_rate_limited" not in errors.values() or attempt == 7:
            break
        delay = max(1, ceil(adapter_type(prop.provider).retry_after(service.http)))
        window_days = max(1, window_days // 2)
        print(f"Provider rate limit. Resuming in {window_days}-day windows after {delay} seconds.", flush=True)
        sleep(delay)
    print(f"Historical snapshots from {start} through {end - timedelta(days=1)}", flush=True)
    for tool, counts in sorted(totals.items()):
        print(tool, counts, flush=True)
    if errors:
        print("Provider work deferred", errors, flush=True)
