"""Interpret simple PMS metric questions and format their verified answers."""
from calendar import month_abbr, month_name
import re
from datetime import date, datetime, timedelta
from chat.chat_financial_answer import PROFIT_UNAVAILABLE, financial_answer, report_period

PROFIT_LOSS = "Profit and loss"

METRICS = {
    "reservations": ("get_reservations", "Reservations", "count"),
    "arrivals": ("get_arrivals", "Scheduled arrivals", "count"),
    "departures": ("get_departures", "Scheduled departures", "count"),
    "new bookings": ("get_booking_activity", "New bookings", "count"),
    "bookings": ("get_booking_activity", "New bookings", "count"),
    "booked rooms": ("get_occupancy", "Booked rooms", "booked_room_nights"),
    "unbooked rooms": ("get_occupancy", "Unbooked rooms", "unbooked_room_nights"),
    "booked occupancy": ("get_occupancy", "Booked occupancy", "booked_occupancy_percent"),
    "occupancy rate": ("get_occupancy", "Booked occupancy", "booked_occupancy_percent"),
    "revenue": ("calculate_revenue", "Revenue", "totals"),
    "posted revenue": ("calculate_revenue", "Revenue", "totals"),
    "profit and loss": ("calculate_revenue", PROFIT_LOSS, "totals"),
    "payments": ("get_payment_summary", "Payments", "totals"),
    "posted payments": ("get_payment_summary", "Payments", "totals"),
}
ALIASES = {
    "reservation count": "reservations", "total reservations": "reservations",
    "reservations created": "new bookings", "reservations made": "new bookings",
    "reservations were created": "new bookings", "reservations were made": "new bookings",
    "scheduled arrivals": "arrivals", "scheduled check-ins": "arrivals", "scheduled check ins": "arrivals",
    "scheduled checkins": "arrivals", "scheduled departures": "departures",
    "scheduled check-outs": "departures", "scheduled check outs": "departures", "scheduled checkouts": "departures",
    "rooms are booked": "booked rooms", "rooms booked": "booked rooms",
    "rooms are unbooked": "unbooked rooms", "rooms unbooked": "unbooked rooms",
    "occupancy": "booked occupancy", "room occupancy": "booked occupancy",
    "room occupancy rate": "booked occupancy", "occupancy percentage": "booked occupancy",
    "rooms were booked": "booked rooms",
    "rooms were unbooked": "unbooked rooms", "rooms were available": "unbooked rooms",
    "rooms available": "unbooked rooms", "available rooms": "unbooked rooms",
    "check-ins": "arrivals", "check-outs": "departures", "check ins": "arrivals", "check outs": "departures",
    "total revenue": "revenue", "total payments": "payments",
    "income": "revenue", "total income": "revenue",
    "profit": "profit and loss", "profit or loss": "profit and loss", "profit/loss": "profit and loss",
    "loss/profit": "profit and loss", "income and profit": "profit and loss",
    "income and profit/loss": "profit and loss", "income and loss/profit": "profit and loss",
    "income and profit or loss": "profit and loss", "revenue and profit": "profit and loss",
    "p&l": "profit and loss",
}
MONTHS = {name.lower(): index for index, name in enumerate(month_name) if index}
MONTH_ALIASES = {**MONTHS, **{name.lower(): index for index, name in enumerate(month_abbr) if index}, "sept": 9}
ISO_DATE = r"\d{4}-\d{2}-\d{2}"
MONTH = rf"(?:{'|'.join(MONTHS)})(?: month)?(?: \d{{4}})?"
MONTH_WORD = rf"(?:{'|'.join(sorted(MONTH_ALIASES, key=len, reverse=True))})\.?"
DAY_NUMBER = r"\d{1,2}(?:st|nd|rd|th)?"
NAMED_DAY = rf"(?:{MONTH_WORD} {DAY_NUMBER}|{DAY_NUMBER} (?:of )?{MONTH_WORD})(?:,? \d{{4}})?"
CALENDAR_DAY = rf"(?:{NAMED_DAY}|{ISO_DATE})"
DAY_RANGE = re.compile(rf"({CALENDAR_DAY}) (?:to|through|and) ({CALENDAR_DAY})", re.I)
PERIOD = rf"(?:today|tomorrow|yesterday|(?:the )?(?:this|last|next) (?:week|month)|{CALENDAR_DAY}(?: (?:to|through|and) {CALENDAR_DAY})?|{MONTH})"
TRAILING_PERIOD = re.compile(rf"\s+(?:(?:on|for|in|from|between|during)\s+)?({PERIOD})\s*[?.!]*$", re.I)
QUESTION = re.compile(
    r"(?:(?:please|can you|could you) )*(?:how many |how much |"
    r"(?:what is|what are|what was|what were|what about|what['\u2019]s) (?:the )?|(?:show|give|tell) me (?:the )?|show |count |chart |plot )?"
    r"(?:(today|tomorrow|yesterday)['\u2019]s )?"
    rf"({'|'.join(map(re.escape, sorted(METRICS.keys() | ALIASES.keys(), key=len, reverse=True)))})"
    r"(?: were there| do we have| did we have| (?:are|were) done| (?:are|were) there)?"
    rf"(?: (?:(?:on|for|in|from|between|during) )?({PERIOD}))?(?: with (?:a )?chart)?\s*[?.!]*",
    re.IGNORECASE,
)
BOOKING_ORDER = re.compile(
    r"(?:(?:please|can you|could you) )*(?:(?:what (?:is|was)|which(?: is| was)?|show(?: me)?|find|tell me|give me|get) )?"
    r"(?:the )?(?:(most recent|latest|last|earliest|first) (?:(?:new|created|made|received) )?(?:reservation|booking)"
    r"(?: (?:that (?:was )?|was )?(?:created|made|placed|received|done|booked))?"
    r"|most recently (?:created|made|placed|received|booked) (?:reservation|booking)"
    r"|(?:reservation|booking) (?:was )?(?:created|made|placed|received|done|booked) (last|first))[?.!]*",
    re.IGNORECASE,
)


def booking_order_call(request, zone):
    question = " ".join(request.question.split())
    trailing = TRAILING_PERIOD.search(question)
    period = trailing[1] if trailing else None
    intent = BOOKING_ORDER.fullmatch(question[:trailing.start()] if trailing else question)
    if not intent:
        return None
    if not period:
        period = next((match[1] for turn in reversed(request.history) if turn.role == "user"
                       and (match := TRAILING_PERIOD.search(turn.text))), None)
    try:
        start, end = metric_dates(period, request.snapshot_date, zone)
    except (ValueError, OverflowError):
        return None
    if not 0 < (end - start).days <= 366:
        return None
    return {"start": start.isoformat(), "end": end.isoformat(),
            "order": "earliest" if (intent[1] or intent[2] or "").lower() in {"first", "earliest"} else "latest"}


def booking_order_answer(start, end, result):
    period = report_period(start, end)
    order = "earliest" if result.get("order") == "earliest" else "latest"
    if result.get("error"):
        if result["error"] in {"cache_warming", "provider_rate_limited", "event_refresh_pending"}:
            return f"Reservation records{period} are still syncing from the PMS."
        if result["error"] == "dates_outside_cached_provider_coverage":
            return f"Saved reservation records do not cover the requested period{period}."
        return f"Reservation creation details are unavailable{period}."
    booking = result.get("booking")
    if booking is None:
        answer = f"I found no reservation with a recorded creation time{period} in the saved stays."
    else:
        created = datetime.fromisoformat(booking["created_at"])
        local_time = created.strftime("%H:%M:%S" if created.second else "%H:%M")
        label = report_period(created.date().isoformat()).removeprefix(" for ")
        answer = f"The {order} reservation found{period} was created **{label} at {local_time}** (property local time)."
        if booking["matches_at_timestamp"] > 1:
            answer += f" {booking['matches_at_timestamp']} reservations share that timestamp."
        else:
            if booking.get("start") and booking.get("end"):
                check_in = report_period(booking["start"]).removeprefix(" for ")
                check_out = report_period(booking["end"]).removeprefix(" for ")
                answer += f" Check-in is **{check_in}** and check-out is **{check_out}**."
            if booking.get("status"):
                answer += f" Current status is **{booking['status'].replace('_', ' ').lower()}**."
    metadata = result.get("data", {})
    if metadata.get("fresh") is False:
        answer += "\n\nThese are last-synced figures."
    if metadata.get("records_without_creation_date"):
        answer += " Some saved reservations have no usable creation timestamp."
    return answer + " The lookup covers saved stays."


def metric_call(request, zone, *, recover_context=False):
    match = QUESTION.fullmatch(" ".join(request.question.split()))
    if not match:
        return None
    prefix, metric, period = match.groups()
    if prefix and period:
        return None
    period = prefix or period
    if period is None and request.history:
        if not recover_context:
            return None
        for turn in reversed(request.history):
            if turn.role == "user" and (previous := TRAILING_PERIOD.search(turn.text)):
                period = previous[1]
                break
    metric = metric.lower()
    try:
        start, end = metric_dates(period, request.snapshot_date, zone)
    except (ValueError, OverflowError):
        return None
    if not 0 < (end - start).days <= 366:
        return None
    name, label, field = METRICS[ALIASES.get(metric, metric)]
    return name, label, field, {"start": start.isoformat(), "end": end.isoformat()}


def compound_metrics(request, zone, *, recover_context=False):
    question = " ".join(request.question.split())
    shared = TRAILING_PERIOD.search(question)
    if shared:
        question = question[:shared.start()]
    clauses = re.split(r"\s*,\s*(?:and\s+)?|\s+and\s+|\s*&\s*", question, flags=re.IGNORECASE)
    if not 2 <= len(clauses) <= 6:
        return []
    calls = []
    for clause in clauses:
        if shared and TRAILING_PERIOD.search(clause):
            return []
        scoped = request.model_copy(update={"question": f"{clause} on {shared[1]}" if shared else clause})
        call = metric_call(scoped, zone, recover_context=recover_context)
        if call is None:
            return []
        if call not in calls:
            calls.append(call)
    return calls if len(calls) > 1 else []


def metric_dates(period, snapshot_date, zone):
    if period is None:
        return snapshot_date, snapshot_date + timedelta(days=1)
    if selected_range := DAY_RANGE.fullmatch(period):
        start, _ = metric_dates(selected_range[1], snapshot_date, zone)
        _, end = metric_dates(selected_range[2], snapshot_date, zone)
        return start, end
    words = period.lower().removeprefix("the ").split()
    offset = {"today": 0, "tomorrow": 1, "yesterday": -1}
    if words[0] in offset:
        day = datetime.now(zone).date() + timedelta(days=offset[words[0]])
        return day, day + timedelta(days=1)
    if re.fullmatch(NAMED_DAY, period, flags=re.I):
        first, second, *year = period.lower().replace(" of ", " ").replace(",", "").replace(".", "").split()
        month, day = (second, first) if first[0].isdigit() else (first, second)
        start = date(int(year[0]) if year else snapshot_date.year, MONTH_ALIASES[month],
                     int(re.sub(r"(?:st|nd|rd|th)$", "", day)))
        return start, start + timedelta(days=1)
    if words[-1] == "week" and words[0] in {"this", "last", "next"}:
        today = datetime.now(zone).date()
        week_shift = {"this": 0, "last": -7, "next": 7}[words[0]]
        start = today + timedelta(days=week_shift - today.weekday())
        return start, start + timedelta(days=7)
    if words[0] in MONTHS:
        year = int(words[-1]) if words[-1].isdigit() else snapshot_date.year
        start = date(year, MONTHS[words[0]], 1)
    elif words[0] in {"last", "this", "next"}:
        today = datetime.now(zone).date()
        shift = {"last": -1, "this": 0, "next": 1}[words[0]]
        year, month = divmod(today.year * 12 + today.month - 1 + shift, 12)
        start = date(year, month + 1, 1)
    else:
        return date.fromisoformat(words[0]), date.fromisoformat(words[-1]) + timedelta(days=1)
    return start, date(start.year + (start.month == 12), start.month % 12 + 1, 1)


def metric_answer(label, field, start, end, result, *, include_daily=True):
    if label == PROFIT_LOSS:
        if result.get(field) is not None:
            return financial_answer("Revenue", start, end, result, include_daily=include_daily, profit_requested=True)
        revenue = metric_answer("Revenue", field, start, end, result, include_daily=include_daily)
        return f"{revenue}\n\n{PROFIT_UNAVAILABLE}"
    value = result.get(field)
    status = result.get("data") or {}
    period = report_period(start, end, name_month=True)
    if value is None:
        if result.get("error") == "dates_outside_cached_provider_coverage":
            return f"The cache does not cover the full requested period, so {label.lower()} is unavailable{period}."
        if result.get("error") == "summary_refresh_pending":
            return f"{label}{period} is still syncing."
        if result.get("error") in {"provider_rate_limited", "cache_warming", "event_refresh_pending"}:
            return f"{label}{period} is still syncing from the PMS."
        if result.get("error") == "posted_financials_unavailable_for_future_dates":
            return f"Posted {label.lower()} is unavailable{period} because the period includes future dates."
        return f"{label} is unavailable{period}."
    if field == "totals":
        return financial_answer(label, start, end, result, include_daily=include_daily)
    suffix = "%" if field == "booked_occupancy_percent" else ""
    answer = f"{label}{period}: **{value:,}{suffix}**."
    if label == "Reservations":
        answer += " This counts reservations whose stays overlap the requested dates."
    if label == "New bookings":
        if status.get("scope") == "reservation_creation_or_latest_update":
            answer += " This counts reservations created during the requested period."
        else:
            answer += " This counts reservations created during the requested period within cached stay coverage."
    if label == "Unbooked rooms":
        answer += " This is the unbooked inventory reported for the period. Sellable availability can differ."
    if status.get("source") == "daily_history":
        answer += "\n\nThis figure comes from the archived daily report."
    elif not status.get("fresh") or (not status.get("complete") and label != "New bookings"):
        answer += "\n\nThis figure comes from the last available snapshot and may be incomplete."
    return answer


def count_phrase(label, count):
    name = label.lower()
    if count == 1:
        name = name.removesuffix("s")
    return f"**{count:,} {name}**"


def metric_report(metrics, provider):
    """Build one compact report when metrics share a period and have numeric values."""
    dates = {(start, end) for _, _, start, end, _ in metrics}
    amounts = any(field == "totals" for _, field, _, _, _ in metrics)
    if len(metrics) < 2 or len(dates) != 1 or amounts:
        answers = [metric_answer(label, field, start, end, result, include_daily=False)
                   for label, field, start, end, result in metrics]
        return "\n\n".join([*answers, f"**Sources:** {provider}."])

    start, end = next(iter(dates))
    period = report_period(start, end, name_month=True).removeprefix(" for ").removeprefix(" from ")
    table = ["| Metric | Value |", "| --- | ---: |"]
    notes = []
    highlights = []
    unavailable = []
    for label, field, _, _, result in metrics:
        metadata = result.get("data") or {}
        value = result.get(field)
        if metadata.get("available") is False or type(value) not in (int, float):
            table.append(f"| {label} | Unavailable |")
            unavailable.append(label.lower())
            notes.append(metric_answer(label, field, start, end, {**result, field: None}))
            continue
        suffix = "%" if field == "booked_occupancy_percent" else ""
        qualifier = ""
        if metadata.get("source") == "daily_history":
            qualifier = " (archived)"
        elif metadata.get("complete") is False:
            qualifier = " (partial coverage)"
        elif metadata.get("fresh") is False:
            qualifier = " (previous sync)"
        table.append(f"| {label} | **{value:,}{suffix}**{qualifier} |")
        if field == "count" and type(value) is int and metadata.get("complete") is not False:
            highlights.append(count_phrase(label, value))
        elif not qualifier:
            highlights.append(f"**{value:,}{suffix}** for {label.lower()}")
        if label == "Unbooked rooms":
            notes.append("Unbooked inventory and sellable availability can differ.")
    sections = []
    if highlights:
        figures = " and ".join(highlights) if len(highlights) < 3 else ", ".join(highlights[:-1]) + f", and {highlights[-1]}"
        sections.append(f"{provider} shows {figures} for the requested period.")
    if unavailable:
        sections.append(f"{provider} has no figures available for {', '.join(unavailable)} for those dates.")
    sections.extend([f"**Period:** {period}.", "\n".join(table)])
    if notes:
        sections.append("\n".join(f"- {note}" for note in dict.fromkeys(notes)))
    return "\n\n".join([*sections, f"**Sources:** {provider}."])
