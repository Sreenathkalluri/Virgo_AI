"""Format verified financial totals for chat replies."""
from calendar import month_name
from datetime import date, timedelta
from decimal import Decimal

BASIS = {
    "posted_revenue_accounts_by_service_date": "Revenue posted to revenue accounts, grouped by service date.",
    "signed_posted_payment_transactions_by_service_date": "Posted payments grouped by service date, including signed adjustments.",
    "consumed_net_order_items": "Net revenue from consumed order items.",
    "signed_charged_payments": "Charged payments including signed adjustments.",
}
PROFIT_UNAVAILABLE = "Profit or loss is unavailable because the connected data does not include expenses."


def report_period(start, end=None, *, name_month=False):
    if not start:
        return ""
    if end is None:
        return f" for {start}"
    try:
        stop = date.fromisoformat(end)
        last_day = (stop - timedelta(days=1)).isoformat()
        if name_month:
            first = date.fromisoformat(start)
            if first.day == stop.day == 1 and (stop - first).days in range(28, 32):
                return f" for {month_name[first.month]} {first.year}"
    except (TypeError, ValueError, OverflowError):
        return f" for {start}"
    return f" for {start}" if last_day == start else f" from {start} through {last_day}"


def currency_totals(totals):
    return ", ".join(f"{currency} {Decimal(amount):,f}" for currency, amount in sorted(totals.items()))


def day_label(value):
    day = date.fromisoformat(value)
    return f"{month_name[day.month]} {day.day}"


def daily_drivers(daily, totals):
    findings = []
    takeaway = ""
    for currency, total in sorted(totals.items()):
        days = sorted((Decimal(amounts[currency]), day) for day, amounts in daily.items() if currency in amounts)
        if len(days) < 2:
            continue
        daily_sum = sum(amount for amount, _ in days)
        negative = [(amount, day) for amount, day in days if amount < 0]
        if negative:
            drivers = negative[:2]
            named_days = " · ".join(f"{day_label(day)}: **{currency} {amount:,f}**" for amount, day in drivers)
            lowest_label = "Lowest day" if len(drivers) == 1 else "Lowest days"
            findings.append(f"- **{lowest_label}.** {named_days}")
            impact = sum(amount for amount, _ in drivers)
            if len(days) > len(drivers):
                if len(drivers) > 1:
                    findings.append(f"- **Lowest days combined.** **{currency} {impact:,f}**")
                findings.append(f"- **All other days.** **{currency} {daily_sum - impact:,f}** combined.")
            if len(negative) > len(drivers):
                share = impact / sum(amount for amount, _ in negative)
                findings.append(f"- **Share of negative amounts.** **{share:.1%}** came from those days ({currency}).")
        best, best_day = days[-1]
        if best > 0:
            findings.append(f"- **Highest day.** {day_label(best_day)}: **{currency} {best:,f}**.")
        if daily_sum != Decimal(total):
            findings.append(f"- **Reconciliation.** The daily values shown sum to **{currency} {daily_sum:,f}**, "
                            f"while the period total is **{currency} {Decimal(total):,f}**.")
            if len(totals) == 1:
                takeaway = "The daily amounts do not add up to the reported total."
        elif len(totals) == 1 and daily_sum < 0 and negative:
            lowest = negative[:2]
            names = " and ".join(day_label(day) for _, day in lowest)
            combined = sum(amount for amount, _ in lowest)
            remaining = daily_sum - combined
            verb = "made the period negative" if remaining > 0 else (
                "was the lowest day" if len(lowest) == 1 else "were the lowest days"
            )
            takeaway = f"{names} {verb}, totaling **{currency} {combined:,f}**."
        elif len(totals) == 1 and best > 0:
            takeaway = f"The highest day was {day_label(best_day)} at **{currency} {best:,f}**."
    return takeaway, findings


def transaction_activity(result):
    rows = []
    categories = []
    for currency, amounts in sorted(result.get("entry_activity", {}).items()):
        positive = Decimal(amounts["positive_total"])
        negative = Decimal(amounts["negative_total"])
        total = Decimal(result["totals"][currency])
        rows.append(
            f"| {currency} | {positive:,f} ({amounts['positive_count']:,}) | "
            f"{negative:,f} ({amounts['negative_count']:,}) | **{total:,f}** |"
        )
        for name, amount in amounts.get("negative_categories", {}).items():
            categories.append(f"| {name} | {currency} {Decimal(amount):,f} |")
    if not rows:
        return ""
    lines = [
        "## Transaction activity",
        "",
        "| Currency | Positive entries | Negative entries | Net total |",
        "| --- | ---: | ---: | ---: |",
        *rows,
        "",
        "Parentheses show entry counts.",
    ]
    if categories:
        lines.extend([
            "", "## Largest negative Mews item types", "",
            "| Item type | Amount |", "| --- | ---: |", *categories, "",
            "The item types show where the amounts were recorded. The posting reasons are unavailable.",
        ])
    return "\n".join(lines)


def financial_answer(label, start, end, result, *, include_daily=True, profit_requested=False):
    period = report_period(start, end, name_month=True)
    totals = currency_totals(result["totals"])
    lead = f"{label}{period} was **{totals}**." if totals else f"No matching {label.lower()} entries were recorded{period}."
    context = []
    count, basis = result.get("count"), BASIS.get(result.get("basis"))
    if type(count) is int:
        unit = "entry" if count == 1 else "entries"
        context.append(f"**{count:,}** matching {unit}.")
    if basis:
        context.append(basis)

    extra = []
    for field, title in (("room_revenue", "Room revenue"), ("booked_adr", "Booked ADR"),
                         ("revenue_per_configured_room_night", "Revenue per configured room night")):
        if amounts := result.get(field):
            extra.append(f"- {title}: **{currency_totals(amounts)}**")
    daily = result.get("by_date", {})
    sections = [lead]
    if profit_requested:
        sections.append(PROFIT_UNAVAILABLE)
    status = result.get("data") or {}
    if status.get("source") == "daily_history":
        sections.append("> **Data note.** This figure comes from the archived daily report.")
    elif status and (not status.get("fresh") or not status.get("complete")):
        if not status.get("complete"):
            note = "Coverage is incomplete. These figures describe the entries available in the snapshot."
        else:
            note = "This snapshot is stale. Recent postings may be missing."
        sections.append(f"> **Data note.** {note}")
    takeaway, drivers = daily_drivers(daily, result["totals"])
    if takeaway:
        sections.append(takeaway)
    details = []
    if drivers:
        details.append("## What drove the total\n\n" + "\n".join(drivers))
    if include_daily and len(daily) > 1:
        rows = [f"| {day} | {currency_totals(amounts) if amounts else 'No entries'} |"
                for day, amounts in sorted(daily.items())]
        details.append("## Daily breakdown\n\n| Date | Amount |\n| --- | ---: |\n" + "\n".join(rows))
    if activity := transaction_activity(result):
        details.append(activity)
    if extra:
        details.append("\n".join(extra))
    if context:
        details.append(" ".join(context))
    if len(details) == 1 and context and not (drivers or extra or result.get("entry_activity")):
        sections.extend(details)
    elif details:
        sections.extend(["## Report details", *details, "---"])
    return "\n\n".join(sections)
