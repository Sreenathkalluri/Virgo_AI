"""Canonical resource vocabulary shared by adapters, cache and reports."""
from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True)
class Resource:
    label: str
    fields: tuple[str, ...]
    financial: bool = False


RESOURCES = MappingProxyType({
    "reservations": Resource("Reservations", ("id", "status", "start", "end", "room_stays")),
    "guests": Resource("Guests", ("id",)),
    "rooms": Resource("Rooms", ("id", "active")),
    "payments": Resource("Payments", ("id", "day", "currency", "amount"), financial=True),
    "services": Resource("Services", ("id", "active")),
    "financial_transactions": Resource("Financial transactions", ("id", "day", "currency", "amount"), financial=True),
    "bills": Resource("Bills", ("id", "status", "created_at"), financial=True),
})
