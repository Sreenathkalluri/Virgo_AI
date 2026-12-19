"""Render retrieved metrics when model synthesis exceeds its time budget."""
from pms.pms_privacy import redact
from chat.chat_daily_metrics import booking_order_answer
from chat.chat_financial_answer import financial_answer, report_period

FIELDS = {
    "get_arrivals": ("Scheduled arrivals", "count", ""),
    "get_departures": ("Scheduled departures", "count", ""),
    "get_booking_activity": ("New bookings within cached stay coverage", "count", ""),
    "get_reservations": ("Reservations", "count", ""),
    "get_occupancy": ("Booked occupancy", "booked_occupancy_percent", "%"),
    "get_room_availability": ("Unbooked rooms", "unbooked_room_nights", ""),
    "get_room_inventory": ("Room resources", "record_count", ""),
}


def partial_answer(trace, *, empty="I couldn’t complete that request. Ask for one hotel metric or one date and I’ll try that first."):
    lines = []
    for entry in trace:
        name, result = entry["name"], entry["result"]
        status = result.get("data") or {}
        if result.get("error") or status.get("available") is False:
            continue
        arguments = entry.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}
        start, end = arguments.get("start"), arguments.get("end")
        period = report_period(start, end)
        caveat = "Archived daily report" if status.get("source") == "daily_history" else ""
        if not caveat and status and (not status.get("fresh") or not status.get("complete")):
            caveat = "Coverage or freshness may be limited"
        if name in FIELDS:
            label, field, suffix = FIELDS[name]
            if name == "get_booking_activity" and status.get("scope") == "reservation_creation_or_latest_update":
                label = "New bookings"
            value = result.get(field)
            if type(value) in (int, float):
                note = f" · {caveat}" if caveat else ""
                lines.append(f"- {label}{period}: **{value:,}{suffix}**{note}")
        elif name == "get_booking_by_creation_time":
            lines.append(booking_order_answer(start, end, result))
        elif name in {"calculate_revenue", "get_payment_summary"} and isinstance(result.get("totals"), dict):
            label = "Revenue" if name == "calculate_revenue" else "Payments"
            lines.append(financial_answer(label, start, end, result))
        elif name == "get_reservation_details" and result.get("found") is True:
            values = [f"**{label}:** {redact(str(result[key]))}"
                      for label, key in (("Status", "status"), ("Check-in", "start"), ("Check-out", "end"))
                      if result.get(key)]
            if values:
                lines.append("Reservation details:\n\n" + "\n".join(f"- {value}" for value in values))
        elif name == "get_guest_information" and result.get("found") is True:
            count = result.get("booking_contact_count")
            lines.append(f"Guest record matched. **{count:,} linked bookings** in the cached coverage."
                         if type(count) is int else "The guest record matched. Linked booking counts are unavailable.")
        elif name in {"get_reservation_details", "get_guest_information"} and result.get("found") is False:
            lines.append("The requested record was not found in the selected hotel’s PMS.")
        elif name in {"search_hotel_knowledge", "search_similar_bookings"}:
            for excerpt in result.get("excerpts", [])[:2]:
                source = redact(excerpt["document"]).replace("\n", " ")
                text = redact(excerpt["text"])[:400].replace("\n", " ")
                lines.append(f"- **{source}** · {text}")
    if not lines:
        return empty
    return "\n\n".join(dict.fromkeys(lines))
