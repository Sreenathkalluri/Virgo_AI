"""Compare plans for the PostgreSQL cursor scan in an isolated, rolled-back schema."""

import os
from pathlib import Path
from statistics import median
from uuid import uuid4

import psycopg
from psycopg import sql


BEFORE = """
    SELECT field, i.value FROM pms_cache_entries e JOIN pms_cache_items i ON i.entry_id = e.id
    WHERE e.name = %s AND e.expires_at > clock_timestamp() AND field > %s ORDER BY field LIMIT %s
"""
AFTER = """
    SELECT field, value FROM pms_cache_items
    WHERE entry_id = (SELECT id FROM pms_cache_entries WHERE name = %s AND expires_at > clock_timestamp())
        AND field > %s ORDER BY field LIMIT %s
"""


def main():
    schema = sql.Identifier(f"virgo_perf_{uuid4().hex}")
    with psycopg.connect(os.environ["PMS_TEST_DATABASE_URL"]) as connection:
        try:
            connection.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
            connection.execute(sql.SQL("SET LOCAL search_path = {}").format(schema))
            schema_file = Path(__file__).resolve().parents[1] / "postgres_cache.sql"
            connection.execute(schema_file.read_text(encoding="utf-8"))
            connection.execute("""
                INSERT INTO pms_cache_entries (name, expires_at)
                SELECT 'perf:' || n, now() + interval '1 hour' FROM generate_series(1, 10) n
            """)
            connection.execute("""
                INSERT INTO pms_cache_items (entry_id, field, value)
                SELECT e.id, lpad(n::text, 10, '0'), '{"status":"confirmed"}'
                FROM pms_cache_entries e CROSS JOIN generate_series(1, 10000) n
            """)
            connection.execute("ANALYZE pms_cache_entries")
            connection.execute("ANALYZE pms_cache_items")
            for cursor in ("", "0000004000", "0000009000"):
                params = ("perf:5", cursor, 1001)
                assert connection.execute(BEFORE, params).fetchall() == connection.execute(AFTER, params).fetchall()
                for label, statement in (("join", BEFORE), ("scoped scan", AFTER)):
                    plans = [
                        connection.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + statement, params)
                        .fetchone()[0][0]
                        for _ in range(9)
                    ]
                    elapsed = median(plan["Execution Time"] for plan in plans)
                    node = plans[-1]["Plan"]["Plans"][-1]["Node Type"]
                    print(f"{cursor!r} {label}: median {elapsed:.3f} ms ({node})")
        finally:
            connection.rollback()


if __name__ == "__main__":
    main()
