"""Metric definitions used to describe and aggregate normalized property data."""
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class Metric:
    label: str
    resources: tuple[str, ...]
    basis: str
    available_when: str
    supported: bool = True


METRICS = {
    "occupancy": Metric("Occupancy", ("rooms", "reservations"), "Booked room nights / usable room nights × 100",
                        "Complete property-local stay coverage and usable inventory"),
    "bookings": Metric("Bookings", ("reservations",), "Count by property-local reservation creation date",
                       "Creation times and reservation coverage"),
    "cancellations": Metric("Cancellations", ("reservations",), "Count reservations currently classified as canceled",
                            "Reservation coverage. A cancellation-date series requires cancellation timestamps"),
    "room_revenue": Metric("Room revenue", ("financial_transactions",), "Sum eligible room entries by currency",
                           "Provider-classified room entries and complete financial date coverage"),
    "revenue": Metric("Revenue", ("financial_transactions",), "Sum eligible revenue entries by currency",
                      "Complete financial coverage on the disclosed provider date basis"),
    "payments": Metric("Payments", ("payments",), "Sum signed posted payments by currency",
                       "Complete payment coverage on the disclosed provider date basis"),
    "adr": Metric("ADR", ("financial_transactions", "reservations"), "Room revenue / booked room nights",
                  "Complete compatible stay and financial coverage; positive room-night denominator"),
    "revpar": Metric("RevPAR", ("financial_transactions", "rooms"), "Room revenue / usable room nights",
                     "Complete compatible inventory and financial coverage; positive room-night denominator"),
    "refunds": Metric("Refunds", ("payments",), "Sum explicitly classified refunds by currency",
                      "Explicit refund classification across the complete period", supported=False),
    "outstanding_balance": Metric("Outstanding balance", ("financial_transactions",),
                                  "Sum verified open balances by currency",
                                  "Complete balance snapshot with provider balance semantics", supported=False),
}


def money_per_night(totals: dict[str, Decimal], nights: int) -> dict[str, str]:
    return {currency: str(round(total / nights, 2)) for currency, total in totals.items()} if nights > 0 else {}
