"""Route canonical records to their owning PostgreSQL table."""

from psycopg import sql


FINANCIAL_TABLES = {
    ("mews", "payments"): "mews_payments",
    ("mews", "bills"): "mews_bills",
    ("mews", "financial_transactions"): "mews_order_items",
    ("cloudbeds", "payments"): "cloudbeds_payments",
    ("cloudbeds", "financial_transactions"): "cloudbeds_financial_transactions",
}
RECORD_TABLES = {
    **FINANCIAL_TABLES,
    **{(provider, entity): f"{provider}_{entity}"
       for provider in ("mews", "cloudbeds")
       for entity in ("reservations", "guests", "rooms", "services")},
}


def records_table(provider, entity):
    return sql.Identifier(RECORD_TABLES.get((provider, entity), "pms_records"))


def record_statement(table, query):
    return sql.SQL(query).format(records=table)
