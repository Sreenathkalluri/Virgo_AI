"""Optional integration checks against PostgreSQL and pgvector."""
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from accounts.api_dependencies import connect
from knowledge_base.embeddings import DIMENSIONS, EmbeddingResult
from knowledge_base.knowledge import property_prefix, publish_knowledge, search_knowledge
from postgres_fixture import PostgresTestCase
from storage.postgres_errors import LeaseBusy, StorageConflict, StorageError
from storage.postgres_store import PostgresStore


class PostgresStorageTests(PostgresTestCase):
    def setUp(self):
        super().setUp()
        self.prefix = "integration:" + uuid4().hex

    def test_pool_checkout_times_out_and_recovers(self):
        store = PostgresStore(self.open_connection, 600, pool_size=1, pool_timeout=0.01)
        with store.transaction():
            with self.assertRaisesRegex(StorageError, "connection pool exhausted"):
                with store.transaction():
                    self.fail("second checkout exceeded the pool capacity")
        with store.transaction() as cursor:
            self.assertEqual(cursor.execute("SELECT 1").fetchone(), (1,))

    def test_expired_records_are_hidden_before_purge(self):
        key = self.prefix
        self.store.set_fields(key, mapping={"a": "first", "b": "second"})
        self.assertEqual(self.store.scan_fields(key, count=1), ("a", {"a": "first"}))
        self.assertEqual(self.store.scan_fields(key, cursor="a", count=1), (0, {"b": "second"}))
        self.store.expire(key, 0)
        self.assertIsNone(self.store.get_field(key, "a"))
        self.store.purge_expired()
        with self.store.transaction() as cursor:
            cursor.execute("SELECT count(*) FROM pms_cache_entries WHERE name = %s", (key,))
            self.assertEqual(cursor.fetchone()[0], 0)

    def test_stage_publication_preserves_snapshot_and_lease_owner(self):
        key, stage, lock = self.prefix, self.prefix + ":stage", self.prefix + ":writer"
        self.store.set_fields(key, "@revision", "previous")
        self.store.set_fields(stage, mapping={"@revision": "new", "a": "entry"})
        with self.store.lock(lock, timeout=10, blocking=False) as owner:
            with self.assertRaises(LeaseBusy):
                with self.store.lock(lock, timeout=10, blocking=False):
                    self.fail("second writer acquired the lease")
            with self.store.batch() as batch:
                batch.lock_keys(stage, lock)
                self.assertEqual(batch.get(lock), owner.token)
                batch.defer()
                batch.rename(stage, key)
                batch.execute()
        self.assertEqual(self.store.get_fields(key, ("@revision", "a")), ["new", "entry"])
        self.assertFalse(self.store.exists(stage))

    def test_queued_provider_events_reschedule_and_expire(self):
        key = self.prefix
        self.store.put_queue_item(key, {"first": 10}, only_if_absent=True)
        self.store.put_queue_item(key, {"second": 20}, only_if_absent=True)
        self.store.put_queue_item(key, {"first": 30}, only_if_present=True)
        self.assertEqual(self.store.queue_items_by_score(key, "-inf", 25, start=0, num=10), ["second"])
        self.store.expire(key, 0)
        self.assertEqual(self.store.queue_size(key), 0)

    def test_postgres_clock_expires_lease_and_rejects_its_former_owner(self):
        key = self.prefix
        with self.store.lock(key, timeout=1, blocking=False) as previous:
            with self.store.transaction() as cursor:
                cursor.execute("SELECT pg_sleep(1.05)")
            self.assertFalse(previous.owned())
            with self.store.lock(key, timeout=10, blocking=False) as current:
                with self.assertRaises(StorageConflict):
                    previous.renew(10)
                self.assertTrue(current.owned())

    @patch("knowledge_base.knowledge.OpenAIEmbeddings")
    def test_pgvector_is_scoped_and_expires(self, model):
        self.prepare_vector_schema()
        prop = SimpleNamespace(id=self.prefix, provider="mews", source_id=self.prefix)
        other = SimpleNamespace(id=self.prefix + "-other", provider="mews", source_id=self.prefix)
        scope = property_prefix(prop)
        connection_patch = patch("knowledge_base.knowledge.knowledge_connection", side_effect=lambda: connect(self.database_url))
        connection_patch.start()
        self.addCleanup(connection_patch.stop)

        vector = [1] + [0] * (DIMENSIONS - 1)
        orthogonal = [0, 1] + [0] * (DIMENSIONS - 2)
        model.return_value.encode.side_effect = lambda texts: EmbeddingResult(
            vector if isinstance(texts, str) else
            [vector if "Check-in" in text else orthogonal for text in texts])
        self.assertEqual(search_knowledge(other, {"query": "Check-in?"}), {"error": "knowledge_not_indexed"})
        publish_knowledge(other, [("other-private.md", "Check-in begins at noon.")])
        with connect(self.database_url) as connection:
            connection.execute("DROP INDEX hotel_knowledge_embedding_idx")
        documents = [(f"other-{i}.md", f"Other hotel guidance {i}.") for i in range(6)]
        publish_knowledge(prop, [*documents, ("policy.md", "Check-in begins at 3 PM.")])
        result = search_knowledge(prop, {"query": "Check-in?"})
        self.assertEqual(result["excerpts"][0]["document"], "policy.md")
        self.assertEqual(result["data"]["matches"], 5)
        self.assertNotIn("other-private.md", [row["document"] for row in result["excerpts"]])
        self.assertEqual(search_knowledge(other, {"query": "Check-in?"})["data"]["matches"], 1)
        with connect(self.database_url) as connection:
            self.assertIsNotNone(connection.execute(
                "SELECT to_regclass('hotel_knowledge_embedding_idx') AS index_name"
            ).fetchone()["index_name"])
            connection.execute("UPDATE hotel_knowledge_corpora SET expires_at = now() WHERE scope = %s", (scope,))
        self.assertEqual(search_knowledge(prop, {"query": "Check-in?"}), {"error": "knowledge_not_indexed"})
        self.store.purge_expired()
        with connect(self.database_url) as connection:
            self.assertIsNone(connection.execute(
                "SELECT 1 FROM hotel_knowledge_chunks WHERE scope = %s", (scope,)
            ).fetchone())
