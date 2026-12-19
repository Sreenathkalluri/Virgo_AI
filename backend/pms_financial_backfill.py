"""Retrieve missing Mews source evidence without rewriting financial amounts."""
import argparse

from pms.snapshots.pms_cache import cache
from pms.snapshots.pms_cache_common import encode
from pms.pms_config import PMSError, properties
from pms.pms_record_storage import record_statement, records_table


def backfill_evidence(service, prop, entity, limit):
    key = service.key(prop, entity)
    table = records_table(prop.provider, entity)
    adapter = service.adapter(prop)
    fetch = getattr(adapter, "fetch_financial_evidence", None)
    if fetch is None:
        raise PMSError("financial_evidence_unsupported")
    with service.store.lock(key + ":evidence-backfill", timeout=300, blocking=False) as lease:
        with service.store.transaction() as cursor:
            ids = [row[0] for row in cursor.execute(record_statement(table, """
                SELECT record_id FROM {records} WHERE scope = %s AND source_payload IS NULL
                ORDER BY record_id LIMIT %s
            """), (key, limit))]
        if not ids:
            return 0, 0
        adapter.validate_connection()
        attached = 0
        for offset in range(0, len(ids), 100):
            batch_ids = frozenset(ids[offset:offset + 100])
            evidence = {}
            for page in fetch(entity, sorted(batch_ids)):
                lease.renew(300)
                for row in page:
                    if row["id"] not in batch_ids or row["id"] in evidence:
                        raise PMSError("unexpected_financial_evidence_record")
                    if row.get("updated_at") and row.get("_source"):
                        evidence[row["id"]] = encode(row)
            with service.store.transaction() as cursor:
                attached += cursor.execute(record_statement(table, """
                    UPDATE {records} AS saved SET source_payload = incoming.payload -> '_source'
                    FROM unnest(%s::text[], %s::jsonb[]) AS incoming(record_id, payload)
                    WHERE saved.scope = %s AND saved.record_id = incoming.record_id
                        AND saved.source_payload IS NULL
                        AND (saved.payload ->> 'updated_at')::timestamptz =
                            (incoming.payload ->> 'updated_at')::timestamptz
                        AND saved.payload ->> 'amount' IS NOT DISTINCT FROM incoming.payload ->> 'amount'
                        AND saved.payload ->> 'currency' IS NOT DISTINCT FROM incoming.payload ->> 'currency'
                        AND saved.payload ->> 'day' IS NOT DISTINCT FROM incoming.payload ->> 'day'
                """), (list(evidence), list(evidence.values()), key)).rowcount
        return len(ids), attached


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--property", required=True)
    parser.add_argument("--dataset", choices=("payments", "financial_transactions"))
    parser.add_argument("--limit", type=int, default=250)
    args = parser.parse_args()
    prop = properties().get(args.property)
    if prop is None or not 1 <= args.limit <= 10000:
        parser.error("select a configured property and a limit from 1 to 10,000")
    service = cache()
    service.store.ensure_schema()
    for entity in (args.dataset,) if args.dataset else ("payments", "financial_transactions"):
        try:
            requested, attached = backfill_evidence(service, prop, entity, args.limit)
        except PMSError as exc:
            print(f"{entity}: deferred ({exc})", flush=True)
            raise SystemExit(1) from None
        print(f"{entity}: requested {requested}, attached {attached}", flush=True)
