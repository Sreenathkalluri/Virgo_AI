"""Read-only Cloudbeds provider integration."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import re
from threading import Lock
from weakref import WeakKeyDictionary

from pms.providers.pms_adapter_base import PMSAdapter, customer_contact, financial_source_fields, identifier, money
from pms.pms_config import ENTITIES, PMSError
from pms.providers.pms_capabilities import FinancialFact, IntegrationCapabilities
from pms.events.pms_webhook import IgnoredWebhook, InvalidWebhook, WebhookChange


DASHBOARD_COUNTS = (
    "arrivals", "departures", "bookings", "cancellations", "stayovers", "inHouse",
    "guestsInHouse", "roomsOccupied", "roomsBlocked", "capacity",
    "arrivalsConfirmed", "departuresConfirmed",
)
ROOM_BLOCK_COUNTS = ("blocked_dates", "courtesy_hold", "out_of_service", "allotment_block")
BASE_URL = "https://api.cloudbeds.com/api/v1.3"
DASHBOARD_BASE_URL = "https://api.cloudbeds.com/api/v1.2"


def dashboard_count(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}", value):
        value = int(value)
    return value if type(value) is int and value >= 0 else None


def dashboard_percentage(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]+)?", value):
        value = float(value)
    if isinstance(value, (int, float, Decimal)) and type(value) is not bool:
        percent = float(value)
        if 0 <= percent <= 100:
            return percent
    return None


def _first_event_value(event, *fields):
    return next((event[field] for field in fields if event.get(field) is not None), None)


class CloudbedsAdapter(PMSAdapter):
    resources = tuple(entity for entity in ENTITIES if entity != "bills")
    capabilities = IntegrationCapabilities(
        "Cloudbeds", "CLOUDBEDS_API_TOKEN", resources,
        reconcile_groups=((0, ("reservations",)), (0, resources[1:])), webhooks=True,
        operational_occupancy=True, daily_provider_report=True, booked_night_lookup=True,
        unique_snapshot_pages=True, snapshot_error_overlap="cloudbeds_overlapping_pages",
    )
    incremental_resources = frozenset({"reservations"})
    _rate_lock = Lock()
    _retry_at = WeakKeyDictionary()

    webhook_subscriptions = (
        "reservation/created", "reservation/status_changed", "reservation/dates_changed",
        "reservation/accommodation_changed", "reservation/deleted", "guest/created",
        "guest/details_changed", "housekeeping/room_condition_changed", "accounting/transaction",
    )

    @staticmethod
    def room_stay_active(stay):
        return stay.get("status") != "cancelled"

    @staticmethod
    def reservation_class(row):
        status = row.get("status")
        if status in {"confirmed", "checked_in", "checked_out"}:
            return "booked"
        if status in {"canceled", "no_show", "not_confirmed"}:
            return "excluded"
        return "other"

    @staticmethod
    def financial_fact(entity, row):
        reportable = entity == "payments" or row.get("category") == "REVENUE"
        room = row.get("account_category") == "ROOM_REVENUE" or row.get("external_relation_kind") == "ROOM_REVENUE"
        return FinancialFact(reportable, room)

    @staticmethod
    def financial_basis(entity):
        return ("signed_posted_payment_transactions_by_service_date" if entity == "payments"
                else "posted_revenue_accounts_by_service_date")

    @classmethod
    def cached_endpoint(cls, entity, tool, metadata):
        if tool == "get_cloudbeds_dashboard":
            return "GET /api/v1.2/getDashboard"
        if tool == "get_operational_occupancy":
            return "GET /api/v1.3/getHousekeepingStatus"
        if entity in {"financial_transactions", "payments"}:
            return "POST /accounting/v1.0/transactions"
        if tool in {"get_reservation_details", "get_guest_information"}:
            return None
        return f"GET /api/v1.3/{cls.lists[entity]}"

    @staticmethod
    def webhook_source(event):
        if not isinstance(event, dict):
            raise InvalidWebhook("Invalid event.")
        try:
            return identifier(_first_event_value(event, "propertyID_str", "propertyId_str", "propertyID", "propertyId"))
        except PMSError:
            raise InvalidWebhook("Invalid event property.") from None

    @staticmethod
    def webhook_changes(event) -> list[WebhookChange]:
        kind = event.get("event")
        if not isinstance(kind, str) or "/" not in kind:
            raise InvalidWebhook("Invalid event type.")
        topic = kind.split("/", 1)[0]
        if topic in {"reservation", "guest", "room", "housekeeping"}:
            entity, names = {
                "reservation": ("reservations", ("reservationID_str", "reservationID", "reservationId")),
                "guest": ("guests", ("guestId_str", "guestID_str", "guestId", "guestID")),
                "room": ("rooms", ("roomID_str", "roomID", "roomId")),
                "housekeeping": ("rooms", ("roomID_str", "roomID", "roomId")),
            }[topic]
            value = _first_event_value(event, *names)
            if value is None and kind == "reservation/invoice_requested":
                return []
            entities = (entity,)
        elif kind == "accounting/transaction":
            value = _first_event_value(event, "transactionId", "transactionID_str", "transactionID")
            entities = ("financial_transactions", "payments")
        else:
            return []
        try:
            record_id = identifier(value)
        except PMSError:
            raise InvalidWebhook("Invalid event identifier.") from None
        version = _first_event_value(event, "eventId", "timestamp", "transactionDateTime")
        event_id = (hashlib.sha256(json.dumps([kind, record_id, version]).encode()).hexdigest()
                    if isinstance(version, (str, int, float)) else None)
        deletion = kind == "reservation/deleted"
        timestamp_value = _first_event_value(event, "timestamp", "transactionDateTime")
        occurred = None
        if isinstance(timestamp_value, str) and "T" in timestamp_value:
            try:
                parsed = datetime.fromisoformat(timestamp_value.replace("Z", "+00:00"))
                if parsed.tzinfo is not None:
                    occurred = parsed.astimezone(timezone.utc)
            except ValueError:
                pass
        return [WebhookChange(entity, record_id, event_id, deletion,
                              "record.deleted" if deletion else "record.refresh", occurred)
                for entity in entities]

    @staticmethod
    def webhook_observations(event, changes):
        if changes:
            return []
        kind = event["event"]
        classification = "unsupported" if kind == "reservation/invoice_requested" else "unknown"
        return [IgnoredWebhook.from_type(classification, kind)]
    lists = {"reservations": "getReservations", "guests": "getGuestList",
             "rooms": "getRooms", "services": "getItems"}
    details = {"reservations": ("getReservation", "reservationID"),
               "guests": ("getGuest", "guestID"), "services": ("getItem", "itemID")}
    ids = {"reservations": "reservationID", "guests": "guestID", "rooms": "roomID",
           "services": "itemID", "payments": "id", "financial_transactions": "id"}

    @property
    def headers(self):
        return {"Authorization": "Bearer " + self.prop.secret(self.prop.token_env), "Accept": "application/json"}

    def call(self, endpoint, args=None):
        field = "propertyIDs" if endpoint in {"getRooms", "getGuestList", "getRoomTypes"} else "propertyID"
        base_url = DASHBOARD_BASE_URL if endpoint in {"getDashboard", "getRoomTypes"} else BASE_URL
        body = self.request("GET", base_url + "/" + endpoint,
                            params={**(args or {}), field: self.prop.source_id}, headers=self.headers)
        if body.get("success") is not True or "data" not in body:
            raise PMSError("invalid_cloudbeds_response")
        return body

    def validate_connection(self):
        row = self.checked(self.call("getHotelDetails")["data"], "propertyID")
        if str(row.get("propertyID")) != self.prop.source_id:
            raise PMSError("provider_property_mismatch")

    def room_type_count(self):
        room_types = set()
        for page in range(1, 101):
            payload = self.call("getRoomTypes", {"pageNumber": page, "pageSize": 100, "includeArchived": "false"})
            rows = payload["data"]
            total = dashboard_count(payload.get("total"))
            if not isinstance(rows, list) or total is None:
                raise PMSError("invalid_cloudbeds_room_types")
            for raw in rows:
                item = self.checked(raw, "propertyID")
                if str(item.get("propertyID")) != self.prop.source_id:
                    raise PMSError("provider_property_mismatch")
                room_id = identifier(item.get("roomTypeID"))
                if room_id in room_types:
                    raise PMSError("repeated_cloudbeds_room_type")
                room_types.add(room_id)
            if len(room_types) == total:
                return total
            if not rows or len(room_types) > total:
                raise PMSError("incomplete_cloudbeds_room_types")
        raise PMSError("pagination_limit")

    def daily_dashboard(self, day):
        row = self.checked(self.call("getDashboard", {"date": day.isoformat()})["data"], "propertyID")
        metrics = {field: dashboard_count(row.get(field)) for field in DASHBOARD_COUNTS}
        if all(value is None for value in metrics.values()):
            raise PMSError("invalid_cloudbeds_dashboard")
        metrics.update({field: dashboard_percentage(row.get(field))
                        for field in ("percentageOccupied", "percentageBlocked")})
        blocks = row.get("roomBlocks")
        if isinstance(blocks, dict):
            metrics["roomBlocks"] = {field: dashboard_count(blocks.get(field)) for field in ROOM_BLOCK_COUNTS}
        return metrics

    def operational_occupancy(self, day):
        checked_in = overdue = guests = 0
        counts_complete = True
        for page in self.list_pages("reservations", {"status": "checked_in"}):
            for row in page:
                if row["status"] != "checked_in":
                    raise PMSError("invalid_cloudbeds_checked_in_status")
                checked_in += 1
                overdue += bool(row["end"] and row["end"] < day.isoformat())
                if row["party_size"] is None:
                    counts_complete = False
                else:
                    guests += row["party_size"]

        rooms = self.call("getHousekeepingStatus")["data"]
        if not isinstance(rooms, list):
            raise PMSError("invalid_cloudbeds_housekeeping")
        occupied = {}
        for raw in rooms:
            row = self.checked(raw, "propertyId")
            room_id = str(row.get("roomID"))
            if room_id not in self.prop.room_ids:
                continue
            if room_id in occupied:
                raise PMSError("duplicate_cloudbeds_housekeeping_room")
            if type(row.get("roomOccupied")) is bool:
                occupied[room_id] = row["roomOccupied"]
        verified = bool(self.prop.room_ids) and occupied.keys() == self.prop.room_ids
        return {
            "date": day.isoformat(),
            "housekeeping_occupied_rooms": sum(occupied.values()) if verified else None,
            "housekeeping_rooms_reported": len(occupied),
            "configured_rooms": len(self.prop.room_ids),
            "checked_in_reservations": checked_in,
            "guests_on_checked_in_reservations": guests if counts_complete else None,
            "past_checkout_reservations": overdue,
        }

    def fetch_initial_data(self, entity):
        if entity in {"payments", "financial_transactions"}:
            yield from self.accounting(entity)
            return
        yield from self.list_pages(entity)

    def fetch_incremental_updates(self, entity, start, end):
        yield from self.list_pages(entity, {
            "modifiedFrom": start.astimezone(self.prop.timezone).strftime("%Y-%m-%d %H:%M:%S"),
            "modifiedTo": end.astimezone(self.prop.timezone).strftime("%Y-%m-%d %H:%M:%S"),
        })

    def list_pages(self, entity, filters=None):
        seen = set()
        received = 0
        expected_total = None
        for page in range(1, 10001):
            params = dict(filters or {})
            if entity != "services":
                params.update(pageNumber=page, pageSize=50)
            if entity == "reservations":
                params["includeAllRooms"] = "true"
            records, total = self.snapshot_page(
                (entity, self.lists[entity], params), lambda: self._normalized_list_page(entity, params),
            )
            ids = {row["id"] for row in records}
            if records and ids <= seen:
                raise PMSError("repeated_cloudbeds_page")
            if len(ids) != len(records) or seen.intersection(ids):
                raise PMSError("cloudbeds_overlapping_pages")
            seen.update(ids)
            yield records
            received += len(records)
            if total is not None:
                if expected_total is not None and total != expected_total:
                    raise PMSError("cloudbeds_pagination_total_changed")
                expected_total = total
                if received >= total:
                    return
            if not records:
                if total is not None:
                    raise PMSError("incomplete_cloudbeds_pagination")
                return
            # getItems is an unpaginated catalog endpoint.
            if entity == "services":
                return
        raise PMSError("pagination_limit")

    def _normalized_list_page(self, entity, params):
        payload = self.call(self.lists[entity], params)
        rows = payload.get("data")
        if entity == "guests" and isinstance(rows, dict):
            rows = list(rows.values())
        if not isinstance(rows, list):
            raise PMSError("invalid_cloudbeds_page")
        if entity == "rooms":
            rows = [room for group in rows for room in self.checked(group, "propertyID")["rooms"]]
        total = payload.get("total")
        if total is not None:
            total = int(total)
            if total < 0:
                raise PMSError("invalid_cloudbeds_page_total")
        return [self.normalize(entity, row) for row in rows], total

    def accounting(self, entity, record_id=None):
        if record_id:
            yield from self.accounting_pages(entity, {
                "field": "id", "operator": "equals", "value": record_id,
            })
            return
        start = self.prop.history_start(entity)
        moment = self.snapshot_journal.started_at if self.snapshot_journal else datetime.now(self.prop.timezone)
        end = moment.astimezone(self.prop.timezone).date() + timedelta(days=1)
        while start < end:
            stop = min(start + timedelta(days=30), end)
            filters = {"and": [
                {"field": "service_date", "operator": "greater_than_or_equal", "value": start.isoformat()},
                {"field": "service_date", "operator": "less_than_or_equal",
                 "value": (stop - timedelta(days=1)).isoformat()},
            ]}
            yield from self.accounting_pages(entity, filters)
            start = stop

    def accounting_pages(self, entity, filters):
        args = {"limit": 100, "sort": [{"field": "id", "direction": "asc"}],
                "filters": filters}
        seen = set()
        for _ in range(10000):
            records, token, has_rows = self.snapshot_page(
                (entity, "accounting", args), lambda: self._normalized_accounting_page(entity, args),
            )
            if token is None:
                yield records
                return
            if not isinstance(token, str) or token in seen or not has_rows:
                raise PMSError("invalid_cloudbeds_accounting_cursor")
            seen.add(token)
            yield records
            args["pageToken"] = token
        raise PMSError("pagination_limit")

    def _normalized_accounting_page(self, entity, args):
        payload = self.request("POST", "https://api.cloudbeds.com/accounting/v1.0/transactions",
                               headers={**self.headers, "X-Property-Id": self.prop.source_id}, json=args)
        rows = payload.get("transactions")
        if not isinstance(rows, list):
            raise PMSError("invalid_cloudbeds_accounting_page")
        return ([self.normalize(entity, row) for row in rows
                 if entity != "payments" or row.get("externalRelationKind") == "PAYMENT"],
                payload.get("nextPageToken"), bool(rows))

    def fetch_record(self, entity, record_id):
        if entity == "rooms":
            data = self.call("getHousekeepingStatus", {"roomIDs": record_id})["data"]
            if not isinstance(data, list):
                raise PMSError("invalid_cloudbeds_room")
            for raw in data:
                raw = self.checked(raw, "propertyID")
                if str(raw.get("roomID")) == record_id:
                    row = self.base_record(entity, record_id)
                    row["housekeeping"] = {
                        key: raw.get(key) for key in
                        ("roomCondition", "roomOccupied", "roomBlocked", "frontdeskStatus")
                    }
                    return row
            # Housekeeping may omit rooms such as archived inventory.
            return next((row for page in self.fetch_initial_data(entity)
                         for row in page if row["id"] == record_id), None)
        if entity in self.details:
            endpoint, field = self.details[entity]
            try:
                raw = self.call(endpoint, {field: record_id})["data"]
            except PMSError as exc:
                if str(exc) == "provider_http_404":
                    return None
                raise
            if entity == "guests" and isinstance(raw, dict):
                # The detail endpoint does not echo guestID in every response.
                raw = {"guestID": record_id, **raw}
            row = self.normalize(entity, raw)
            if row["id"] != record_id:
                raise PMSError("provider_record_mismatch")
            return row
        return next((row for page in self.accounting(entity, record_id)
                     for row in page if row["id"] == record_id), None)

    def fetch_customer_contact(self, record_id):
        self.validate_connection()
        try:
            raw = self.call("getGuest", {"guestID": identifier(record_id)})["data"]
        except PMSError as exc:
            if str(exc) == "provider_http_404":
                return None
            raise
        if raw is None or raw == {}:
            return None
        raw = self.checked(self.checked(raw, "propertyID"), "propertyId")
        if raw.get("guestID") is not None and identifier(raw["guestID"]) != record_id:
            raise PMSError("provider_record_mismatch")
        if raw.get("isAnonymized") is True:
            return None
        names = (raw.get("guestFirstName"), raw.get("guestLastName"))
        if not any(names):
            names = (raw.get("guestName"),)
        return customer_contact(names=names, email=raw.get("guestEmail"),
                                phone=raw.get("guestPhone") or raw.get("guestCellPhone"))

    def normalize(self, entity, raw):
        raw = self.checked(self.checked(raw, "propertyID"), "propertyId")
        created = raw.get("dateCreated") or raw.get("createdAt") or raw.get("transactionDatetime")
        updated = raw.get("dateModified")
        if entity == "guests":
            created = raw.get("guestDateCreated")
            updated = raw.get("guestDateModified")
        row = self.base_record(entity, raw.get(self.ids[entity]), raw.get("status", raw.get("roomStatus")),
                               created, updated)
        if entity == "reservations":
            guests = raw.get("guestList") or {}
            main_guest = next((key for key, guest in guests.items() if guest.get("isMainGuest") is True), None)
            row.update(start=self.local_date(raw.get("startDate")), end=self.local_date(raw.get("endDate")),
                       guest_id=raw.get("guestID") or raw.get("primaryGuestID") or main_guest,
                       guest_ids=[identifier(key) for key in guests] if isinstance(guests, dict) else [])
            party = [raw.get("adults"), raw.get("children")]
            row["party_size"] = sum(map(int, party)) if all(
                re.fullmatch(r"[0-9]{1,4}", str(value)) for value in party
            ) else None
            rooms = raw.get("rooms")
            if rooms is None and ("assigned" in raw or "unassigned" in raw):
                rooms = [*(raw.get("assigned") or []), *(raw.get("unassigned") or [])]
            row["room_stays"] = [
                {"room_id": str(room["roomID"]) if room.get("roomID") else None,
                 "start": self.local_date(room.get("roomCheckIn") or room.get("startDate")),
                 "end": self.local_date(room.get("roomCheckOut") or room.get("endDate")),
                 "status": room.get("roomStatus")}
                for room in (rooms or [])
            ]
        elif entity == "rooms":
            row.update(active=not raw.get("archivedAt"), room_type_id=raw.get("roomTypeID"),
                       virtual=raw.get("isVirtual"), private=raw.get("isPrivate"),
                       blocked_today=raw.get("roomBlocked"))
        elif entity == "services":
            row["category_id"] = raw.get("categoryID")
        elif entity in {"payments", "financial_transactions"}:
            account = raw.get("account") or {}
            audit = financial_source_fields(raw, (
                "id", "amount", "currency", "currencyScale", "serviceDate", "transactionDatetime",
                "sourceId", "sourceKind", "externalRelationId", "externalRelationKind",
            ))
            audit["account"] = financial_source_fields(account, ("chartOfAccountType", "category"))
            row.update(amount=money(raw.get("amount")), currency=raw.get("currency"),
                       currency_scale=raw.get("currencyScale"),
                       day=self.local_date(raw.get("serviceDate")),
                       transaction_day=self.local_date(raw.get("transactionDatetime")),
                       category=account.get("chartOfAccountType"),
                       account_category=account.get("category"),
                       reservation_id=raw.get("sourceId") if raw.get("sourceKind") == "RESERVATION" else None,
                       external_relation_kind=raw.get("externalRelationKind"), _source=audit)
        elif entity == "guests":
            row["reservation_id"] = raw.get("reservationID")
            row["reservation_created_at"] = self.utc(raw.get("dateCreated"))
            row["reservation_updated_at"] = self.utc(raw.get("dateModified"))
            row["anonymized"] = raw.get("isAnonymized") is True
        return row
