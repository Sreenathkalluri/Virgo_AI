"""Reservation, occupancy, and financial calculations from cached PMS records."""
import hashlib
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal

from pms.providers.pms_adapters import adapter_type, capabilities
import pms.snapshots.pms_cache_common as pms_cache_common
from pms.pms_record_storage import FINANCIAL_TABLES, records_table
from pms.pms_config import PMSError
from pms.pms_metrics import money_per_night


class PMSReports:
    @staticmethod
    def stale_summary_status(meta, saved):
        status = {**meta, "fresh": False, "complete": False, "error": "summary_refresh_pending",
                  "summary_published_at": saved.get("summarized_at")}
        for field in ("polled_through", "reconciled_at", "last_event_at"):
            status.pop(field, None)
        return status

    def booking_by_creation_time(self, _name, query):
        meta, pages = self.covered("reservations", query)
        selected = None
        selected_at = None
        ties = 0
        missing = 0
        for page in pages:
            for row in page:
                created = row.get("created_at")
                try:
                    parsed = datetime.fromisoformat(created)
                    if parsed.utcoffset() is None:
                        raise ValueError("Timestamp has no timezone")
                    local = parsed.astimezone(self.prop.timezone)
                except (TypeError, ValueError, OverflowError):
                    missing += 1
                    continue
                if not query.start <= local.date() < query.end:
                    continue
                if parsed == selected:
                    ties += 1
                    continue
                if selected is None or (parsed < selected if query.order == "earliest" else parsed > selected):
                    selected = parsed
                    selected_at = local
                    ties = 1
                    details = {field: row.get(field) for field in ("status", "start", "end")}
        booking = None
        if selected_at is not None:
            booking = {"created_at": selected_at.isoformat(), "matches_at_timestamp": ties}
            if ties == 1:
                booking.update(details)
        return {"booking": booking, "order": query.order,
                "data": {**meta, "complete": False, "scope": "reservations_in_cached_stay_coverage",
                         "records_without_creation_date": missing}}

    def find_booked_night(self, through):
        """Find a verifiable occupied night from the cached Cloudbeds stays."""
        if not self.prop.room_ids:
            raise PMSError("physical_room_inventory_not_configured")
        meta, pages = self.cache.scan(self.prop, "reservations", allow_stale=True, cached_only=True)
        source = adapter_type(self.prop.provider)
        classify = source.reservation_class
        candidates = set()
        for page in pages:
            for row in page:
                if classify(row) != "booked":
                    continue
                for stay in row.get("room_stays") or ():
                    if (not source.room_stay_active(stay) or stay.get("room_id") not in self.prop.room_ids
                            or not stay.get("start") or not stay.get("end")):
                        continue
                    start, end = date.fromisoformat(stay["start"]), date.fromisoformat(stay["end"])
                    latest = min(through, end - timedelta(days=1))
                    if start <= latest and latest.isoformat() >= meta.get("coverage_from", ""):
                        candidates.add(latest)
        for day in sorted(candidates, reverse=True):
            result = self.execute("get_occupancy", {"start": day.isoformat(),
                                                   "end": (day + timedelta(days=1)).isoformat()})
            if (result.get("booked_occupancy_percent") or 0) > 0:
                return day
        return None

    def reservations(self, name, query, *, snapshot=None):
        if name == "get_booking_activity" and adapter_type(self.prop.provider).reservation_activity_supported:
            if query.start < self.prop.history_from:
                raise PMSError("dates_outside_configured_reporting_coverage")
            if query.start > pms_cache_common.now().astimezone(self.prop.timezone).date():
                raise PMSError("booking_activity_unavailable_for_future_dates")
            saved = self.cache.booking_activity(self.prop, query.start, query.end,
                                                refresh=self.warm_daily or not self.cached_only)
            if (self.cached_only and not self.warm_daily and self.cache.background_reads
                    and not saved["status"]["fresh"] and query.end - query.start == timedelta(days=1)):
                self.cache.enqueue_snapshot_items(self.prop, (f"activity:{query.start}",))
            if not saved["status"]["available"] and query.end - query.start == timedelta(days=1):
                archived = self.history(name, query.start)
                if archived is not None:
                    return {**archived, "data": {**archived["data"], "error": saved["status"].get("error")}}
            return {**{key: value for key, value in saved.items() if key != "status"}, "data": saved["status"]}
        occupancy = name in {"get_occupancy", "get_room_availability"}
        if occupancy and capabilities(self.prop.provider).provider_availability and not self.prop.room_ids:
            return self.cache.mews_room_availability(self.prop, query.start, query.end, allow_stale=self.allow_stale,
                                                     cached_only=self.cached_only)
        if occupancy and not self.prop.room_ids:
            raise PMSError("physical_room_inventory_not_configured")
        start, end = query.start.isoformat(), query.end.isoformat()
        movement = {"get_arrivals": "arrivals", "get_departures": "departures"}.get(name)
        field = {"arrivals": "start", "departures": "end"}.get(movement)
        status = getattr(query, "status", None)
        dashboard_movements = self.dashboard and name == "get_reservations" and status is None
        daily_movement = movement is not None and (query.end - query.start).days == 1
        daily_summary = (daily_movement or dashboard_movements) and (query.end - query.start).days == 1
        booking_activity = name == "get_booking_activity"
        daily_bookings = booking_activity and (query.end - query.start).days == 1
        daily_occupancy = occupancy and (query.end - query.start).days == 1
        nightly_occupancy = occupancy and self.dashboard and not daily_occupancy
        summary_id = start if daily_summary else f"{start}:bookings" if daily_bookings else None
        if daily_occupancy:
            rooms = "\0".join(sorted(self.prop.room_ids)).encode()
            scope = hashlib.sha256(rooms).hexdigest()[:24]
            summary_id = f"{start}:occupancy:{scope}"
        meta, pages = snapshot if snapshot is not None else self.covered(
            "reservations", query,
            include_revision=daily_summary or dashboard_movements or daily_bookings or daily_occupancy or nightly_occupancy,
            summary_day=summary_id,
        )
        if occupancy and meta.get("coverage_unverified"):
            raise PMSError(meta.get("error") or "cache_warming")
        revision = meta.pop("_revision", None)
        saved = meta.pop("_daily_summary", None)
        saved_current = saved["summary"] if saved and saved["revision"] == revision else None
        key = self.cache.key(self.prop, "reservations") if revision else None
        bookings_key = (key, revision, start, end, name) if key and daily_bookings else None
        if bookings_key is not None:
            totals = self.cache.query_summary(bookings_key) or saved_current
            if totals is not None and self.warm_daily and saved_current is None:
                self.cache.save_daily_query_summary(key, summary_id, revision, totals)
            if totals is None and self.defer_daily:
                if saved is None:
                    raise PMSError("summary_refresh_pending")
                totals = saved["summary"]
                meta = self.stale_summary_status(meta, saved)
            if totals is not None:
                details = {**meta, "complete": False, "scope": "reservations_in_cached_stay_coverage",
                           "records_without_creation_date": totals["records_without_creation_date"]}
                return {**{field: totals[field] for field in ("count", "by_date", "by_status")}, "data": details}
        occupancy_key = (key, revision, summary_id) if key and daily_occupancy else None
        if occupancy_key is not None:
            totals = self.cache.query_summary(occupancy_key) or saved_current
            if totals is not None:
                if self.warm_daily and saved_current is None:
                    self.cache.save_daily_query_summary(key, summary_id, revision, totals)
                return {**totals, "data": meta}
            if self.defer_daily:
                if saved is None:
                    raise PMSError("summary_refresh_pending")
                return {**saved["summary"], "data": self.stale_summary_status(meta, saved)}
        nightly_key = (key, revision, start, end, "nightly_occupancy") if key and nightly_occupancy else None
        if nightly_key is not None and (totals := self.cache.query_summary(nightly_key)) is not None:
            return {**totals, "data": meta}
        movement_key = (key, revision, start, end) if key and (daily_movement or dashboard_movements) else None
        cached = self.cache.query_summary(movement_key) if movement_key is not None else None
        if key and daily_summary and (cached is None or "count" not in cached):
            use_background = self.defer_daily or (
                self.allow_stale and self.cache.background_reads and not self.warm_daily
                and query.start == datetime.now(self.prop.timezone).date()
            )
            if saved_current:
                cached = saved_current
            elif use_background and (cached is None or dashboard_movements):
                if saved is None:
                    raise PMSError(meta.get("error") or "summary_refresh_pending")
                cached = saved["summary"]
                meta = self.stale_summary_status(meta, saved)
        if cached is not None:
            if daily_movement:
                count = cached["movements"][movement]
                return {"count": count, "by_date": {start: count} if count else {}, "data": meta}
            if "count" in cached:
                return {**cached, "data": meta}
        source = adapter_type(self.prop.provider)
        classify = source.reservation_class
        count = 0
        sample = []
        days = Counter()
        statuses = Counter()
        booked_stays = stay_nights = missing_created = 0
        occupied = {}
        collect_movements = dashboard_movements or daily_movement
        arrivals = departures = 0
        for page in pages:
            if booking_activity:
                for row in page:
                    created = row.get("created_at")
                    if not created:
                        missing_created += 1
                        continue
                    day = datetime.fromisoformat(created).astimezone(self.prop.timezone).date().isoformat()
                    if start <= day < end:
                        count += 1
                        days[day] += 1
                        statuses[row.get("status") or "unspecified"] += 1
                continue
            for row in page:
                row_start, row_end, row_status = (row.get(key) for key in ("start", "end", "status"))
                if row_start is None or row_end is None or row_status is None:
                    raise PMSError("reservation_dates_or_status_missing")
                if status is not None and row_status != status:
                    continue
                classification = classify(row)
                if collect_movements and classification != "excluded":
                    arrivals += start <= row_start < end
                    departures += start <= row_end < end
                if field:
                    day = row_start if field == "start" else row_end
                    if not start <= day < end or classification == "excluded":
                        continue
                    days[day] += 1
                elif not (row_start < end and row_end > start):
                    continue
                count += 1
                if name == "get_reservations":
                    statuses[row_status] += 1
                    if classification == "booked":
                        stay_nights += max(0, (date.fromisoformat(row_end) - date.fromisoformat(row_start)).days)
                        booked_stays += 1
                    if not self.dashboard and len(sample) < 10:
                        sample.append({"start": row_start, "end": row_end, "status": row_status})
                if not occupancy or classification != "booked":
                    continue
                stays = row.get("room_stays")
                if not stays:
                    raise PMSError("booked_reservation_room_assignment_incomplete")
                for stay in stays:
                    if not source.room_stay_active(stay):
                        continue
                    room = stay["room_id"]
                    if not stay["start"] or not stay["end"]:
                        raise PMSError("booked_reservation_room_dates_missing")
                    day = max(date.fromisoformat(stay["start"]), query.start)
                    end_day = min(date.fromisoformat(stay["end"]), query.end)
                    if day < end_day and room not in self.prop.room_ids:
                        raise PMSError("booked_reservation_room_assignment_incomplete")
                    while day < end_day:
                        occupied.setdefault(day, set()).add(room)
                        day += timedelta(days=1)
        if occupancy:
            room_count = len(self.prop.room_ids)
            room_nights = room_count * (query.end - query.start).days
            booked_nights = sum(map(len, occupied.values()))
            totals = {"rooms": room_count, "booked_room_nights": booked_nights,
                      "unbooked_room_nights": room_nights - booked_nights,
                      "booked_occupancy_percent": round(100 * booked_nights / room_nights, 2)}
            if nightly_occupancy:
                totals["by_night"] = {
                    day.isoformat(): round(100 * len(occupied.get(day, ())) / room_count, 2)
                    for day in (query.start + timedelta(days=offset) for offset in range((query.end - query.start).days))
                }
                if nightly_key is not None:
                    self.cache.query_summary(nightly_key, totals)
            if occupancy_key is not None:
                self.cache.query_summary(occupancy_key, totals)
                if self.warm_daily:
                    self.cache.save_daily_query_summary(key, summary_id, revision, totals)
            return {**totals, "data": meta}
        if booking_activity:
            # Reservations are cached by stay coverage. Creation dates can predate that coverage.
            meta = {**meta, "complete": False, "scope": "reservations_in_cached_stay_coverage",
                    "records_without_creation_date": missing_created}
        if meta.get("coverage_unverified"):
            if not count and not arrivals and not departures:
                raise PMSError(meta.get("error") or "cache_warming")
            count = count or None
            arrivals = arrivals or None
            departures = departures or None
        result = {"count": count, "by_date": dict(sorted(days.items())), "data": meta}
        if name in {"get_reservations", "get_booking_activity"}:
            result["by_status"] = dict(statuses)
        if bookings_key is not None:
            totals = {"count": count, "by_date": result["by_date"], "by_status": result["by_status"],
                      "records_without_creation_date": missing_created}
            self.cache.query_summary(bookings_key, totals)
            if self.warm_daily:
                self.cache.save_daily_query_summary(key, summary_id, revision, totals)
        if name == "get_reservations":
            result.update(sample=sample, sample_truncated=count > len(sample),
                          booked_stays=booked_stays,
                          average_scheduled_stay_nights=round(stay_nights / booked_stays, 2) if booked_stays else None)
        if collect_movements:
            movements = {"arrivals": arrivals, "departures": departures}
            if dashboard_movements:
                result["movements"] = movements
            if movement_key is not None:
                summary = {"movements": movements}
                if dashboard_movements:
                    summary.update(count=count, by_status=result["by_status"],
                                   average_scheduled_stay_nights=result["average_scheduled_stay_nights"])
                self.cache.query_summary(movement_key, summary)
                if daily_summary and dashboard_movements:
                    self.cache.save_daily_query_summary(key, start, revision, summary)
        return result

    def financial(self, name, query):
        if query.end - timedelta(days=1) > datetime.now(self.prop.timezone).date():
            raise PMSError("posted_financials_unavailable_for_future_dates")
        payments = name == "get_payment_summary"
        entity = "payments" if payments else "financial_transactions"
        start, end = query.start.isoformat(), query.end.isoformat()
        # Only reports without configured-room ratios can share the dashboard summary.
        use_summary = (self.dashboard or payments or not self.prop.room_ids) and (query.end - query.start).days == 1
        meta, pages = self.covered(entity, query, include_revision=use_summary,
                                   summary_day=start if use_summary else None)
        revision = meta.pop("_revision", None)
        saved = meta.pop("_daily_summary", None)
        key = self.cache.key(self.prop, entity) if revision else None
        summary_key = (key, revision, start, end) if key else None
        canonical = bool(meta.get("canonical_records") or (
            meta.get("provider") == self.prop.provider and (self.prop.provider, entity) in FINANCIAL_TABLES
        ))
        if summary_key is not None:
            cached = self.cache.query_summary(summary_key)
            saved_current = saved["summary"] if saved and saved["revision"] == revision else None
            cached = cached or saved_current
            if cached is not None:
                if self.warm_daily and saved_current is None:
                    self.cache.save_daily_query_summary(key, start, revision, cached)
                return {**cached, "data": meta}
            if self.defer_daily:
                historical = query.start < pms_cache_common.now().astimezone(self.prop.timezone).date()
                if not (historical and canonical and meta.get("complete")):
                    if saved is not None:
                        return {**saved["summary"], "data": self.stale_summary_status(meta, saved)}
                    if not historical:
                        raise PMSError("summary_refresh_pending")
                    archived = self.history(name, query.start)
                    if archived and archived["data"]["complete"]:
                        return archived
        if (summary_key is not None and self.dashboard
                and (canonical
                     or query.start < pms_cache_common.now().astimezone(self.prop.timezone).date())):
            table = records_table(self.prop.provider, entity) if canonical else None
            records = self.cache.store.financial_day_records(key, revision, start, table=table)
            if records is None:
                raise PMSError("cache_changed_during_read")
            pages = (records,)
        source = adapter_type(self.prop.provider)
        report_fact = source.financial_fact
        totals = Counter()
        room_totals = Counter()
        daily_totals = {}
        positive_totals = Counter()
        negative_totals = Counter()
        positive_counts = Counter()
        negative_counts = Counter()
        negative_categories = defaultdict(Counter)
        refunds = Counter()
        refund_count = 0
        count = 0
        for page in pages:
            for row in page:
                fact = report_fact(entity, row)
                if not fact.reportable:
                    continue
                day = row.get("day")
                if not day:
                    raise PMSError("financial_effective_date_missing")
                if not start <= day < end:
                    continue
                currency, amount = row.get("currency"), row.get("amount")
                if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency) or amount is None:
                    raise PMSError("financial_currency_or_amount_missing")
                amount = Decimal(amount)
                totals[currency] += amount
                if payments and row.get("payment_kind") == "Refund":
                    refunds[currency] += amount
                    refund_count += 1
                daily_totals.setdefault(day, Counter())[currency] += amount
                if amount > 0:
                    positive_totals[currency] += amount
                    positive_counts[currency] += 1
                elif amount < 0:
                    negative_totals[currency] += amount
                    negative_counts[currency] += 1
                    if (negative_category := fact.negative_category) is not None:
                        if not isinstance(negative_category, str) or not re.fullmatch(
                                r"[A-Za-z][A-Za-z0-9_-]{0,63}", negative_category):
                            negative_category = "Unclassified"
                        negative_categories[currency][negative_category] += amount
                if not payments and fact.room_revenue:
                    room_totals[currency] += amount
                count += 1
        basis = source.financial_basis(entity)
        result = {"basis": basis, "count": count, "totals": {k: str(v) for k, v in totals.items()}, "data": meta}
        if refund_count:
            result["classified_refunds"] = {"count": refund_count, "totals": {k: str(v) for k, v in refunds.items()}}
        result["entry_activity"] = {
            currency: {
                "positive_total": str(positive_totals[currency]),
                "positive_count": positive_counts[currency],
                "negative_total": str(negative_totals[currency]),
                "negative_count": negative_counts[currency],
                "negative_categories": {
                    category: str(amount) for category, amount in
                    sorted(negative_categories.get(currency, {}).items(), key=lambda item: (item[1], item[0]))[:3]
                },
            }
            for currency in totals
        }
        if not payments and meta.get("fresh") and meta.get("complete"):
            # A fully covered day without matching items contributes zero to the range.
            result["by_date"] = {
                day: {currency: str(daily_totals.get(day, {}).get(currency, Decimal("0.00")))
                      for currency in sorted(totals)}
                for day in ((query.start + timedelta(days=offset)).isoformat()
                            for offset in range((query.end - query.start).days))
            }
        elif not payments or (query.end - query.start).days <= 31:
            result["by_date"] = {day: {currency: str(amount) for currency, amount in amounts.items()}
                                 for day, amounts in sorted(daily_totals.items())}
        if room_totals:
            result["room_revenue"] = {k: str(v) for k, v in room_totals.items()}
        if room_totals and not self.dashboard:
            occupancy = self.execute("get_occupancy", query.model_dump()) if self.prop.room_ids else None
            if occupancy and "rooms" in occupancy:
                booked = occupancy["booked_room_nights"]
                available = occupancy["rooms"] * (query.end - query.start).days
                result["booked_adr"] = money_per_night(room_totals, booked)
                result["revenue_per_configured_room_night"] = money_per_night(room_totals, available)
                if meta.get("complete") and occupancy["data"].get("complete"):
                    result["adr"] = money_per_night(room_totals, booked)
                    result["revpar"] = money_per_night(room_totals, occupancy.get("usable_room_nights") or 0)
                result["occupancy_data"] = occupancy["data"]
            elif occupancy:
                result["occupancy_data"] = occupancy
        if summary_key is not None:
            summary = {field: value for field, value in result.items() if field != "data"}
            self.cache.query_summary(summary_key, summary)
            if self.warm_daily:
                self.cache.save_daily_query_summary(key, start, revision, summary)
        return result
