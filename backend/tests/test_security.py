from unittest import TestCase
from unittest.mock import patch
from unittest.mock import MagicMock

import psycopg
from fastapi import HTTPException
from fastapi.testclient import TestClient

from main import app, require_user
from accounts.security import RateLimits
from accounts.api_dependencies import pooled_session_connections


class SecurityTests(TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_cross_origin_browser_writes_and_non_json_forms_are_rejected(self):
        with patch("accounts.api_dependencies.psycopg.connect") as connect:
            foreign = self.client.post("/auth/logout", json={}, headers={"Origin": "https://untrusted.example"})
            form = self.client.post("/auth/logout", data={"action": "logout"},
                                    headers={"Origin": "http://localhost:5713"})
            allowed = self.client.post("/auth/logout", json={}, headers={"Origin": "http://localhost:5713"})
        self.assertEqual(foreign.status_code, 403)
        self.assertNotIn("access-control-allow-origin", foreign.headers)
        self.assertEqual(form.status_code, 415)
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.headers["access-control-allow-origin"], "http://localhost:5713")
        connect.assert_not_called()

    def test_security_headers_and_host_checks(self):
        response = self.client.get("/health")
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        self.assertEqual(response.headers["x-frame-options"], "DENY")
        self.assertIn("frame-ancestors 'none'", response.headers["content-security-policy"])
        self.assertEqual(self.client.get("/health", headers={"Host": "untrusted.example"}).status_code, 400)

    def test_readiness_reports_dependency_failure_without_disclosing_details(self):
        with patch("routes.health.connect", side_effect=psycopg.OperationalError("private database address")):
            response = self.client.get("/ready")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"status": "unavailable"})
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(self.client.get("/health").status_code, 200)

    def test_readiness_does_not_require_legacy_email_approval_table(self):
        connection = MagicMock()
        with patch("routes.health.connect") as connect:
            connect.return_value.__enter__.return_value = connection
            self.assertEqual(self.client.get("/ready").json(), {"status": "ready"})
        statements = [call.args[0] for call in connection.execute.call_args_list]
        self.assertEqual(statements, [
            "SELECT 1 FROM app_users LIMIT 1",
            "SELECT 1 FROM app_sessions LIMIT 1",
        ])

    def test_readiness_checks_pms_storage_when_properties_are_configured(self):
        with (patch("routes.health.connect"), patch("routes.health.properties", return_value={"hotel": object()}),
              patch("routes.health.cache") as cache):
            store = cache.return_value.store
            store.event_schema_ready.return_value = False
            self.assertEqual(self.client.get("/ready").status_code, 503)
            store.event_schema_ready.return_value = True
            self.assertEqual(self.client.get("/ready").json(), {"status": "ready"})
            store.transaction.assert_called_once()

    def test_request_ids_are_generated_per_request(self):
        first = self.client.get("/health", headers={"X-Request-ID": "untrusted"})
        second = self.client.get("/health")
        self.assertRegex(first.headers["X-Request-ID"], r"^[a-f0-9]{32}$")
        self.assertNotEqual(first.headers["X-Request-ID"], second.headers["X-Request-ID"])

    def test_session_pool_bounds_concurrent_checkouts_and_recovers(self):
        connection = MagicMock(closed=False, broken=False)
        opener = MagicMock(return_value=connection)
        checkout = pooled_session_connections(opener, pool_size=1, pool_timeout=0.01)
        with checkout():
            with self.assertRaises(HTTPException) as raised:
                with checkout():
                    self.fail("Pool exceeded its capacity")
            self.assertEqual(raised.exception.status_code, 503)
        with checkout() as reused:
            self.assertIs(reused, connection)
        opener.assert_called_once()

    def test_session_pool_releases_capacity_after_connection_failure(self):
        opener = MagicMock(side_effect=[psycopg.OperationalError(), MagicMock(closed=False, broken=False)])
        checkout = pooled_session_connections(opener, pool_size=1, pool_timeout=0.01)
        with self.assertRaises(psycopg.OperationalError):
            with checkout():
                self.fail("Connection should have failed")
        with checkout():
            pass

    def test_body_limit_applies_to_declared_and_streamed_bodies(self):
        for body in (b" " * 65537, iter([b" " * 32768, b" " * 32769])):
            response = self.client.post("/auth/login", content=body, headers={"Content-Type": "application/json"})
            self.assertEqual(response.status_code, 413)

    def test_admin_cannot_gain_access_from_display_role(self):
        user = {"id": 1, "email": "operator@example.com", "account_role": "admin"}
        with (
            patch.dict(app.dependency_overrides, {require_user: lambda: user}),
            patch.dict("os.environ", {"ADMIN_EMAILS": "different@example.com"}),
            patch("routes.pms.cache") as cache,
        ):
            response = self.client.post("/pms/test/sync")
        self.assertEqual(response.status_code, 403)
        cache.assert_not_called()

    def test_database_error_is_sanitized(self):
        with (patch.dict("os.environ", {"DATABASE_URL": "postgresql://example.invalid/fixture"}),
              patch("accounts.api_dependencies.psycopg.connect", side_effect=psycopg.OperationalError("private-connection-detail"))):
            response = self.client.post("/auth/login", json={"email": "audit@example.com", "password": "test-password-123456"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"detail": "Database temporarily unavailable."})
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_rate_limits_return_retry_after_and_reset(self):
        limits = RateLimits()
        with patch("accounts.security.monotonic", side_effect=[0, 1, 2, 60]):
            limits.check("test", "client", 2)
            limits.check("test", "client", 2)
            with self.assertRaises(HTTPException) as raised:
                limits.check("test", "client", 2)
            self.assertEqual(raised.exception.status_code, 429)
            self.assertEqual(raised.exception.headers, {"Retry-After": "58"})
            limits.check("test", "client", 2)
