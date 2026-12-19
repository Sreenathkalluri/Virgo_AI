"""Build a portfolio overview from independently scoped property results."""
from chat.chat_daily_metrics import count_phrase
from chat.chat_financial_answer import currency_totals, report_period
from pms.pms_privacy import redact

COUNT_TOOLS = {"get_arrivals", "get_departures", "get_reservations", "get_booking_activity"}


def portfolio_count_table(properties):
    property_metrics = [
        {(metric["tool"], metric["label"]): metric for metric in (entry.get("metrics") or [])}
        for entry in properties
    ]
    columns = list(dict.fromkeys(key for metrics in property_metrics for key in metrics))
    periods = {(metric["start"], metric["end"]) for metrics in property_metrics for metric in metrics.values()}
    labels = [label for _, label in columns]
    rows = ["| Property | " + " | ".join(labels) + " |", "| --- | " + " | ".join(["---:"] * len(columns)) + " |"]
    partial = stale = missing = False
    for entry, metrics in zip(properties, property_metrics):
        name = entry["name"].replace("|", r"\|")
        cells = [f"{name} ({entry['provider']})"]
        for column in columns:
            metric = metrics.get(column)
            if not metric or type(metric["count"]) is not int:
                cells.append("Unavailable")
                missing = True
                continue
            count = f"{metric['count']:,}"
            if not metric["complete"]:
                count += " (partial)"
                partial = True
            if not metric["fresh"]:
                count += " (saved)"
                stale = True
            if len(periods) != 1:
                count += report_period(metric["start"], metric["end"])
            cells.append(count)
        rows.append("| " + " | ".join(cells) + " |")
    totals = ["**Total across selected properties**"]
    highlights = []
    unavailable = []
    for column, label in zip(columns, labels):
        entries = [metrics.get(column) for metrics in property_metrics]
        if (all(item and item["complete"] and type(item["count"]) is int for item in entries)
                and len({(item["start"], item["end"]) for item in entries}) == 1):
            total = sum(item["count"] for item in entries)
            totals.append(f"**{total:,}**")
            highlights.append(count_phrase(label, total))
        else:
            totals.append("Unavailable")
            unavailable.append(label.lower())
    rows.append("| " + " | ".join(totals) + " |")

    sections = []
    if highlights:
        figures = " and ".join(highlights) if len(highlights) < 3 else ", ".join(highlights[:-1]) + f", and {highlights[-1]}"
        sections.append(f"The PMS data shows {figures} across the {len(properties)} selected properties.")
    if unavailable:
        sections.append(f"A combined total is unavailable for {', '.join(unavailable)}.")
    if len(periods) == 1:
        start, end = next(iter(periods))
        sections.append(f"**Period:** {report_period(start, end, name_month=True).removeprefix(' for ').removeprefix(' from ')}.")
    sections.append("\n".join(rows))
    notes = []
    if partial or missing:
        notes.append("Totals require complete counts from every selected property.")
    if len(periods) != 1:
        notes.append("The reporting dates are shown beside each count. Totals use matching dates only.")
    if stale:
        notes.append("Saved figures come from a previous PMS sync.")
    if notes:
        sections.append(" ".join(notes))
    return "\n\n".join(sections)


def portfolio_financial_table(properties):
    first = next(entry["financial"] for entry in properties if entry.get("financial"))
    rows = [f"| Property | Period | {first['label']} |", "| --- | --- | ---: |"]
    for entry in properties:
        metric = entry.get("financial")
        property_name = entry["name"].replace("|", r"\|")
        period = "Unavailable"
        amount = "Unavailable"
        if metric:
            period = report_period(metric["start"], metric["end"], name_month=True).strip()
            period = period.removeprefix("for ").removeprefix("from ")
            if metric["totals"] is not None:
                amount = currency_totals(metric["totals"]) or "No matching entries"
                if not metric["complete"]:
                    amount += " (partial)"
                elif not metric["fresh"]:
                    amount += " (saved)"
        rows.append(f"| {property_name} ({entry['provider']}) | {period} | {amount} |")
    return "\n".join(rows)


def portfolio_overview(question, properties):
    if any(entry.get("financial") for entry in properties):
        return portfolio_financial_table(properties)
    if any(entry.get("metrics") for entry in properties):
        return portfolio_count_table(properties)
    metrics = [property_info.get("metric") for property_info in properties]
    first = next((metric for metric in metrics if metric), None)
    if first and all(not metric or metric["tool"] == first["tool"] for metric in metrics):
        comparable = all(not metric or (metric["start"], metric["end"]) ==
                         (first["start"], first["end"]) for metric in metrics)
        period = report_period(first["start"], first["end"], name_month=True) if first["start"] else ""
        if not comparable:
            summary = f"A portfolio total for {first['label'].lower()} is unavailable because the reporting dates differ."
        elif all(metric and metric["complete"] and type(metric["count"]) is int for metric in metrics):
            total = sum(metric["count"] for metric in metrics)
            summary = f"**{total:,} {first['label'].lower()}** across all {len(metrics)} selected properties{period}."
            if not all(metric["fresh"] for metric in metrics):
                summary += " At least one property uses a previously synced snapshot."
            if first["tool"] == "get_room_type_count":
                summary += " Each property’s room types are counted separately."
        else:
            summary = f"A portfolio total for {first['label'].lower()} is unavailable{period} because coverage is incomplete."
        rows = ["| Property | Count |", "| --- | ---: |"]
        for entry, metric in zip(properties, metrics):
            name = entry["name"].replace("|", r"\|")
            count = "Unavailable"
            if metric and type(metric["count"]) is int:
                count = f"{metric['count']:,}"
                if not metric["complete"]:
                    count += " (partial)"
                if not comparable:
                    count += report_period(metric["start"], metric["end"])
            rows.append(f"| {name} | {count} |")
        return summary + "\n\n" + "\n".join(rows)

    return None


def model_portfolio_overview(question, properties):
    from chat.llm import grounded_answer

    evidence = [
        {
            "property": entry["name"], "provider": entry["provider"],
            "answer": redact(entry["text"])[:3500] if entry.get("text") else None,
            "financial": entry.get("financial"), "metric": entry.get("metric"),
            "metrics": entry.get("metrics"),
        }
        for entry in properties
    ]
    structured = None
    if any(entry.get("financial") for entry in properties):
        structured = portfolio_financial_table(properties)
    elif any(entry.get("metric") or entry.get("metrics") for entry in properties):
        structured = portfolio_overview(question, properties)
    return grounded_answer(
        redact(question), {"properties": evidence, "verified_comparison": structured},
        instructions=(
            "Write a concise portfolio overview from this evidence. Use exact figures and include dates. "
            "Use the verified comparison for totals and tables when present. Never merge different currencies "
            "or accounting definitions. Identify properties without data. Do not add a heading or repeat full "
            "property reports."
        ),
    )
