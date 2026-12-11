import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.errors import UniqueViolation
import auth
import main

PASSWORD = "test-only-long-password-123"
EMAIL = "person@example.com"


class AuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.password_hash = auth.password_hasher.hash(PASSWORD)

    def setUp(self):
        self.connect = MagicMock()
        self.execute = self.connect.return_value.__enter__.return_value.execute
        app = FastAPI()
        router, _ = auth.build_auth(self.connect)
        app.include_router(router)
        self.client = TestClient(app)
        self.body = {"email": EMAIL, "password": PASSWORD}

    def test_signup_stores_hash_and_normalizes_email(self):
        self.execute.return_value.fetchone.return_value = {"id": 1, "email": EMAIL}
        result = self.client.post("/auth/signup", json={**self.body, "email":"PERSON@example.com"})
        self.assertEqual(result.status_code, 201)
        _, params = self.execute.call_args.args
        self.assertEqual(params[0], EMAIL)
        self.assertNotEqual(params[1], PASSWORD)
        self.assertTrue(auth.password_hasher.verify(PASSWORD, params[1]))
        self.assertNotIn("password_hash", result.text)

    def test_duplicate_signup(self):
        self.execute.side_effect = UniqueViolation()
        self.assertEqual(self.client.post("/auth/signup",json=self.body).status_code,409)

    def test_login_sets_cookie_and_stores_only_token_hash(self):
        self.execute.return_value.fetchone.return_value = {
            "id":1, "email":EMAIL, "password_hash":self.password_hash,"is_active":True}
        result = self.client.post("/auth/login",json=self.body)
        self.assertEqual(result.status_code,200)
        token = self.client.cookies.get(auth.COOKIE_NAME)
        self.assertTrue(token)
        header = result.headers["set-cookie"].lower()
        self.assertIn("httponly",header)
        self.assertIn("samesite=lax",header)
        inserts = [c for c in self.execute.call_args_list if "INSERT INTO app_sessions" in c.args[0]]
        params = inserts[0].args[1]
        self.assertEqual(params[0],auth.hash_token(token))
        self.assertNotEqual(params[0],token)
        self.assertGreater(params[1],datetime.now(timezone.utc))
        self.assertNotIn(token,result.text)

    def test_invalid_password_and_unknown_user_are_generic(self):
        for row in [None, {"id":1,"email":EMAIL,"password_hash":self.password_hash,"is_active":True}]:
            self.execute.return_value.fetchone.return_value=row
            result=self.client.post("/auth/login",json={**self.body,"password":"incorrect-long-password"})
            self.assertEqual(result.status_code,401)
            self.assertEqual(result.json()["detail"],"Invalid email or password.")
            self.assertNotIn("set-cookie",result.headers)

    def test_inactive_user_cannot_login(self):
        self.execute.return_value.fetchone.return_value={
            "id":1,"email":EMAIL,"password_hash":self.password_hash,"is_active":False}
        self.assertEqual(self.client.post("/auth/login",json=self.body).status_code,401)

    def test_missing_session_does_not_query(self):
        self.assertEqual(self.client.get("/auth/me").status_code,401)
        self.connect.assert_not_called()

    def test_session_status_handles_missing_expired_and_valid_sessions(self):
        response = self.client.get("/auth/session")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"user": None})
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.connect.assert_not_called()
        self.client.cookies.set(auth.COOKIE_NAME, "fake-session")
        self.execute.return_value.fetchone.return_value = None
        self.assertEqual(self.client.get("/auth/session").json(), {"user": None})
        self.execute.return_value.fetchone.return_value = {"id": 1, "email": EMAIL}
        self.assertEqual(self.client.get("/auth/session").json(), {"user": {"id": 1, "email": EMAIL}})

    def test_session_query_checks_expiry_and_active_user(self):
        self.client.cookies.set(auth.COOKIE_NAME,"fake-session")
        self.execute.return_value.fetchone.return_value=None
        self.assertEqual(self.client.get("/auth/me").status_code,401)
        query,params=self.execute.call_args.args
        self.assertIn("s.expires_at > NOW()",query)
        self.assertIn("u.is_active = TRUE",query)
        self.assertEqual(params,(auth.hash_token("fake-session"),))

    def test_valid_session_returns_only_public_user(self):
        self.client.cookies.set(auth.COOKIE_NAME,"fake-session")
        self.execute.return_value.fetchone.return_value={"id":1,"email":EMAIL}
        self.assertEqual(self.client.get("/auth/me").json(),{"user":{"id":1,"email":EMAIL}})

    def test_password_change_checks_current_password_and_revokes_other_sessions(self):
        self.client.cookies.set(auth.COOKIE_NAME, "fake-session")
        self.execute.return_value.fetchone.side_effect = [
            {"id": 1, "email": EMAIL}, {"password_hash": self.password_hash},
        ]
        replacement = "a-different-long-password"
        result = self.client.post("/auth/password", json={
            "current_password": PASSWORD, "new_password": replacement,
        })
        self.assertEqual(result.status_code, 200)
        update, revoke = self.execute.call_args_list[-2:]
        self.assertTrue(auth.password_hasher.verify(replacement, update.args[1][0]))
        self.assertEqual(revoke.args[1], (1, auth.hash_token("fake-session")))
        self.assertNotIn(replacement, result.text)

    def test_incorrect_current_password_does_not_write(self):
        self.client.cookies.set(auth.COOKIE_NAME, "fake-session")
        self.execute.return_value.fetchone.side_effect = [
            {"id": 1, "email": EMAIL}, {"password_hash": self.password_hash},
        ]
        result = self.client.post("/auth/password", json={
            "current_password": "wrong", "new_password": "a-different-long-password",
        })
        self.assertEqual(result.status_code, 400)
        self.assertEqual(self.execute.call_count, 2)

    def test_saving_preferences_checks_property_access_and_preserves_role(self):
        self.client.cookies.set(auth.COOKIE_NAME, "fake-session")
        self.execute.return_value.fetchone.side_effect = [
            {"id": 1, "email": EMAIL},
            {"display_name": "Alex Morgan", "default_property_id": "hotel-1",
             "account_role": "Manager", "account_plan": None},
        ]
        with patch("pms_config.authorized_property") as authorize:
            response = self.client.post("/auth/profile", json={
                "display_name": " Alex Morgan ", "default_property_id": "hotel-1",
                "account_role": "Owner",
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["account_role"], "Manager")
        self.assertEqual(self.execute.call_args.args[1], ("Alex Morgan", "hotel-1", 1))
        authorize.assert_called_once_with("hotel-1", {"id": 1, "email": EMAIL})

    def test_logout_revokes_and_clears_cookie(self):
        self.client.cookies.set(auth.COOKIE_NAME,"fake-session")
        result=self.client.post("/auth/logout")
        self.assertEqual(result.status_code,200)
        self.assertIn("DELETE FROM app_sessions",self.execute.call_args.args[0])
        self.assertIn("Max-Age=0",result.headers["set-cookie"])

    def test_untrusted_browser_origin_rejected_before_database(self):
        result=self.client.post("/auth/login",json=self.body,headers={"Origin":"https://untrusted.example"})
        self.assertEqual(result.status_code,403)
        self.connect.assert_not_called()



    def test_unapproved_signup_creates_no_account_or_session(self):
        self.execute.return_value.fetchone.return_value = None
        result = self.client.post("/auth/signup", json=self.body)
        self.assertEqual(result.status_code, 403)
        query, params = self.execute.call_args.args
        self.assertIn("WHERE EXISTS", query)
        self.assertIn("is_approved = TRUE", query)
        self.assertEqual(params[2], EMAIL)
        self.assertNotIn("set-cookie", result.headers)

    def test_login_requires_approved_email_in_query(self):
        self.execute.return_value.fetchone.return_value = None
        self.assertEqual(self.client.post("/auth/login", json=self.body).status_code, 401)
        query = self.execute.call_args.args[0]
        self.assertIn("JOIN approved_emails", query)
        self.assertIn("a.is_approved = TRUE", query)

    def test_approval_rechecked_before_creating_session(self):
        self.execute.return_value.fetchone.side_effect = [
            {"id": 1, "email": EMAIL, "password_hash": self.password_hash, "is_active": True},
            None,
        ]
        result = self.client.post("/auth/login", json=self.body)
        self.assertEqual(result.status_code, 401)
        self.assertNotIn("set-cookie", result.headers)
        self.assertIn("JOIN approved_emails", self.execute.call_args.args[0])

    def test_existing_session_blocked_after_approval_removed(self):
        self.client.cookies.set(auth.COOKIE_NAME, "existing-session")
        self.execute.return_value.fetchone.side_effect = [
            {"id": 1, "email": EMAIL},
            None,
        ]
        self.assertEqual(self.client.get("/auth/me").status_code, 200)
        self.assertEqual(self.client.get("/auth/me").status_code, 401)
        for call in self.execute.call_args_list:
            self.assertIn("JOIN approved_emails", call.args[0])
            self.assertIn("a.is_approved = TRUE", call.args[0])


class ProtectedRouteTests(unittest.TestCase):
    @patch("orchestrator.complete_message")
    def test_every_hotel_route_rejects_unauthenticated_requests(self,complete):
        client=TestClient(main.app)
        for path,body in [
            ("/hotels/hotel-001/chat",{"question":"Review","snapshot_date":"2026-10-21"}),
            ("/hotels/hotel-001/chat/rag",{"question":"Review","snapshot_date":"2026-10-21"}),
            ("/pms/hotel-001/sync",None),
        ]:
            self.assertEqual(client.post(path,json=body).status_code,401)
        for path in ("/hotels", "/hotels/hotel-001/dashboard?snapshot_date=2026-10-21",
                     "/pms/hotel-001/cache-status", "/pms/hotel-001/sync-status"):
            self.assertEqual(client.get(path).status_code,401)
        self.assertEqual(client.post("/hotels/hotel-001/embeddings?snapshot_date=2026-10-21").status_code,404)
        complete.assert_not_called()

    def test_auth_validation_does_not_echo_password(self):
        result=TestClient(main.app).post("/auth/signup",json={"email":"bad","password":"secret"})
        self.assertEqual(result.status_code,422)
        self.assertNotIn("secret",result.text)
