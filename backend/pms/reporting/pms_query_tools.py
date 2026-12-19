"""Validated PMS tool schemas shared by chat and dashboards."""
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class DateRange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: date
    end: date


class ReservationFilter(DateRange):
    status: str | None = Field(default=None, max_length=40)


class BookingOrder(DateRange):
    order: Literal["latest", "earliest"] = "latest"


class InventoryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RecordQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    record_id: str = Field(min_length=1, max_length=160)


TOOLS = {
    "get_reservations": (ReservationFilter, "Count stays overlapping a date range. Includes status breakdown, booked length of stay and a small sample."),
    "get_arrivals": (DateRange, "Count scheduled arrivals by local date, excluding cancellations and no-shows."),
    "get_departures": (DateRange, "Count scheduled departures by local date, excluding cancellations and no-shows."),
    "get_booking_activity": (DateRange, "Count new reservations by creation date and current status. When supported, includes separate modification and combined activity counts."),
    "get_booking_by_creation_time": (BookingOrder, "Find the latest or earliest reservation created in a local date range. Returns creation time, status, check-in and check-out without guest or reservation identifiers."),
    "get_room_inventory": (InventoryQuery, "Count PMS room resources by status and report the configured physical inventory."),
    "get_guest_directory_summary": (InventoryQuery, "Count cached guest records without exposing names or identifiers."),
    "get_service_inventory": (InventoryQuery, "Count cached services by kind or category."),
    "get_reservation_details": (RecordQuery, "Look up a reservation by its exact PMS ID. Returns status and dates."),
    "get_guest_information": (RecordQuery, "Check a guest alias and report linked booking count without guest identifiers."),
    "get_occupancy": (DateRange, "Calculate booked occupancy across configured physical rooms."),
    "get_operational_occupancy": (DateRange, "For the current Cloudbeds property date, compare housekeeping-reported occupied rooms with guests and reservations still marked checked in. Use exactly one day."),
    "get_cloudbeds_dashboard": (DateRange, "Read the provider-reported daily summary for the current date in the property's timezone. Use exactly one day."),
    "get_room_availability": (DateRange, "Calculate unbooked configured rooms. This is not sellable inventory."),
    "calculate_revenue": (DateRange, "Calculate provider-specific revenue by currency. End date is exclusive."),
    "get_payment_summary": (DateRange, "Summarize provider payment amounts by currency. End date is exclusive."),
}


def tool_definitions():
    return [{"type": "function", "function": {"name": name, "description": description,
                                             "parameters": model.model_json_schema()}}
            for name, (model, description) in TOOLS.items()]
