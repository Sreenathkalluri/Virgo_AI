"""Run database-backed tests in a fresh schema per test."""
import os
from pathlib import Path
from unittest import TestCase, skipUnless
from uuid import uuid4

from psycopg import sql
from psycopg.conninfo import make_conninfo

from accounts.api_dependencies import connect
from storage.postgres_store import PostgresStore


@skipUnless(os.getenv("PMS_POSTGRES_TESTS") == "1", "Requires a PostgreSQL test database")
class PostgresTestCase(TestCase):
    def setUp(self):
        self.addCleanup(self.drop_schema)
        self.schema = "virgo_test_" + uuid4().hex
        self.base_url = os.getenv("PMS_TEST_DATABASE_URL") or os.getenv("PMS_DATABASE_URL") or os.getenv("DATABASE_URL", "")
        with connect(self.base_url) as connection:
            connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.database_url = make_conninfo(
            self.base_url.replace("postgresql+psycopg://", "postgresql://", 1),
            options=f"-c search_path={self.schema}",
        )
        self.store = PostgresStore(self.open_connection, 21600)

    def prepare_vector_schema(self):
        self.database_url = make_conninfo(self.database_url, options=f"-c search_path={self.schema},public")
        backend = Path(__file__).resolve().parents[1]
        with connect(self.database_url) as connection:
            for script in ("postgres_cache.sql", "postgres_knowledge.sql"):
                connection.execute((backend / script).read_text(encoding="utf-8"))

    def open_connection(self):
        connection = connect(self.database_url)
        self.addCleanup(connection.close)
        return connection

    def drop_schema(self):
        with connect(self.base_url) as connection:
            connection.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(self.schema)))
