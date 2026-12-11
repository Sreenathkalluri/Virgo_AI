from unittest import TestCase
from unittest.mock import patch

import psycopg
from fastapi import HTTPException
from fastapi.testclient import TestClient

from main import app, require_user
from security import RateLimits


class SecurityTests(TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_cross_origin_browser_writes_and_non_json_forms_are_rejected(self):
        with patch("api_dependencies.psycopg.connect") as connect:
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
        with patch("api_dependencies.psycopg.connect", side_effect=psycopg.OperationalError("private-connection-detail")):
            response = self.client.post("/auth/login", json={"email": "audit@example.com", "password": "test-password-123456"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"detail": "Database temporarily unavailable."})
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_rate_limits_return_retry_after_and_reset(self):
        limits = RateLimits()
        with patch("security.monotonic", side_effect=[0, 1, 2, 60]):
            limits.check("test", "client", 2)
            limits.check("test", "client", 2)
            with self.assertRaises(HTTPException) as raised:
                limits.check("test", "client", 2)
            self.assertEqual(raised.exception.status_code, 429)
            self.assertEqual(raised.exception.headers, {"Retry-After": "58"})
            limits.check("test", "client", 2)
