"""SQL operations for expiring cache entries, record fields, and queues."""
from storage.postgres_errors import StorageConflict


class Statements:
    def __init__(self, cursor, ttl):
        self.cursor = cursor
        self.default_ttl = ttl

    def run(self, statement, params=()):
        return self.cursor.execute(statement, params)

    def lock_key(self, key):
        self.run("SELECT pg_advisory_xact_lock(hashtextextended(%s, 6107))", (key,))

    def ping(self):
        return self.run("SELECT true").fetchone()[0]

    def entry(self, key):
        return self.run("""
            SELECT id, value, extract(epoch FROM expires_at - clock_timestamp())
            FROM pms_cache_entries WHERE name = %s AND expires_at > clock_timestamp()
        """, (key,)).fetchone()

    def ensure_entry(self, key):
        self.lock_key(key)
        row = self.entry(key)
        if row:
            return row[0]
        self.run("DELETE FROM pms_cache_entries WHERE name = %s", (key,))
        return self.run("""
            INSERT INTO pms_cache_entries(name, expires_at)
            VALUES (%s, clock_timestamp() + %s * interval '1 second') RETURNING id
        """, (key, self.default_ttl)).fetchone()[0]

    def get(self, key):
        row = self.entry(key)
        return row[1] if row else None

    def exists(self, key):
        return self.entry(key) is not None

    def ttl(self, key):
        row = self.entry(key)
        return max(0, round(row[2])) if row else -2

    def set(self, key, value, *, ttl_seconds, only_if_absent=False):
        self.lock_key(key)
        if only_if_absent and self.exists(key):
            return False
        self.run("""
            INSERT INTO pms_cache_entries(name, value, expires_at)
            VALUES (%s, %s, clock_timestamp() + %s * interval '1 second')
            ON CONFLICT(name) DO UPDATE SET value = excluded.value, expires_at = excluded.expires_at
        """, (key, value, ttl_seconds))
        return True

    def delete(self, key):
        self.lock_key(key)
        return self.run("DELETE FROM pms_cache_entries WHERE name = %s", (key,)).rowcount

    def expire(self, key, seconds):
        self.lock_key(key)
        return bool(self.run("""
            UPDATE pms_cache_entries SET expires_at = clock_timestamp() + %s * interval '1 second'
            WHERE name = %s AND expires_at > clock_timestamp()
        """, (seconds, key)).rowcount)

    def rename(self, source, target):
        for key in sorted((source, target)):
            self.lock_key(key)
        if not self.exists(source):
            raise StorageConflict()
        self.delete(target)
        self.run("UPDATE pms_cache_entries SET name = %s WHERE name = %s", (target, source))
        return True

    def get_fields(self, key, fields):
        values = dict(self.run("""
            SELECT field, i.value FROM pms_cache_entries e JOIN pms_cache_items i ON i.entry_id = e.id
            WHERE e.name = %s AND e.expires_at > clock_timestamp() AND field = ANY(%s)
        """, (key, list(fields))).fetchall())
        return [values.get(field) for field in fields]

    def get_field(self, key, field):
        return self.get_fields(key, (field,))[0]

    def has_field(self, key, field):
        return self.get_field(key, field) is not None

    def same_records(self, first, second):
        return self.run("""
            WITH records AS (
                SELECT e.name, i.field, i.value
                FROM pms_cache_entries e JOIN pms_cache_items i ON i.entry_id = e.id
                WHERE e.name IN (%s, %s) AND e.expires_at > statement_timestamp() AND left(i.field, 1) <> '@'
            )
            SELECT NOT EXISTS (
                SELECT 1 FROM (SELECT field, value FROM records WHERE name = %s) a
                FULL JOIN (SELECT field, value FROM records WHERE name = %s) b USING (field)
                WHERE a.value IS DISTINCT FROM b.value
            )
        """, (first, second, first, second)).fetchone()[0]

    def set_fields(self, key, field=None, value=None, *, mapping=None, prefer_newer=False):
        mapping = mapping if mapping is not None else {field: value}
        entry = self.ensure_entry(key)
        inserted = self.run("""
            INSERT INTO pms_cache_items(entry_id, field, value)
            SELECT %s, field, value FROM unnest(%s::text[], %s::text[]) AS rows(field, value)
            ON CONFLICT DO NOTHING
        """, (entry, list(mapping), list(mapping.values()))).rowcount
        if inserted != len(mapping):
            self.run("""
                UPDATE pms_cache_items AS i SET value = rows.value
                FROM unnest(%s::text[], %s::text[]) AS rows(field, value)
                WHERE i.entry_id = %s AND i.field = rows.field AND i.value IS DISTINCT FROM rows.value
                    AND CASE WHEN %s THEN
                        (i.value::jsonb ->> 'updated_at') IS NULL OR
                        (rows.value::jsonb ->> 'updated_at')::timestamptz >=
                            (i.value::jsonb ->> 'updated_at')::timestamptz
                    ELSE true END
            """, (list(mapping), list(mapping.values()), entry, prefer_newer))
        return inserted

    def delete_fields(self, key, *fields):
        self.lock_key(key)
        return self.run("""
            DELETE FROM pms_cache_items i USING pms_cache_entries e
            WHERE e.name = %s AND e.expires_at > clock_timestamp() AND i.entry_id = e.id AND i.field = ANY(%s)
        """, (key, list(fields))).rowcount

    def scan_fields(self, key, cursor=0, count=1000):
        rows = self.run("""
            SELECT field, value FROM pms_cache_items
            WHERE entry_id = (
                SELECT id FROM pms_cache_entries WHERE name = %s AND expires_at > clock_timestamp()
            ) AND field > %s
            ORDER BY field LIMIT %s
        """, (key, cursor or "", count + 1)).fetchall()
        return (rows[count - 1][0] if len(rows) > count else 0), dict(rows[:count])

    def queue_score(self, key, field):
        row = self.run("""
            SELECT score FROM pms_cache_entries e JOIN pms_cache_items i ON i.entry_id = e.id
            WHERE e.name = %s AND e.expires_at > clock_timestamp() AND field = %s
        """, (key, field)).fetchone()
        return row[0] if row else None

    def queue_size(self, key):
        return self.run("""
            SELECT count(*) FROM pms_cache_entries e JOIN pms_cache_items i ON i.entry_id = e.id
            WHERE e.name = %s AND e.expires_at > clock_timestamp() AND score IS NOT NULL
        """, (key,)).fetchone()[0]

    def put_queue_item(self, key, mapping, *, only_if_absent=False, only_if_present=False):
        field, score = next(iter(mapping.items()))
        if only_if_present:
            self.lock_key(key)
            self.run("""
                UPDATE pms_cache_items i SET score = %s FROM pms_cache_entries e
                WHERE e.name = %s AND e.expires_at > clock_timestamp() AND i.entry_id = e.id AND field = %s
            """, (score, key, field))
            return 0
        entry = self.ensure_entry(key)
        clause = "DO NOTHING" if only_if_absent else "DO UPDATE SET score = excluded.score"
        return self.run(
            "INSERT INTO pms_cache_items(entry_id, field, score) VALUES (%s, %s, %s) "
            "ON CONFLICT (entry_id, field) " + clause, (entry, field, score),
        ).rowcount

    def queue_slice(self, key, start, stop):
        return self.queue_items_by_score(key, "-inf", "+inf", start=start, num=stop - start + 1)

    def queue_items_by_score(self, key, minimum, maximum, *, start, num):
        rows = self.run("""
            SELECT field FROM pms_cache_entries e JOIN pms_cache_items i ON i.entry_id = e.id
            WHERE e.name = %s AND e.expires_at > clock_timestamp() AND score BETWEEN %s AND %s
            ORDER BY score, field OFFSET %s LIMIT %s
        """, (key, float(minimum), float(maximum), start, num)).fetchall()
        return [row[0] for row in rows]
