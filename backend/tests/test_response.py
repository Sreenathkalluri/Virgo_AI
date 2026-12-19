import unittest
from types import SimpleNamespace
from datetime import timezone
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
import main


class ResponseTests(unittest.TestCase):
    def setUp(self):
        def authorize(property_id, user):
            return SimpleNamespace(id=property_id, timezone=timezone.utc, provider="mews")

        for mock in (patch("pms.pms_config.authorized_property", side_effect=authorize),
                     patch("pms.snapshots.pms_cache.cache")):
            mock.start()
            self.addCleanup(mock.stop)

    def test_explicit_customer_lookup_is_private_to_the_current_chat_response(self):
        contact = {"name": "Example Guest", "email": "guest@example.invalid", "phone": "555-0102"}
        main.app.dependency_overrides[main.require_user] = lambda: {"id": 1, "email": "operator@example.com"}
        self.addCleanup(main.app.dependency_overrides.pop, main.require_user, None)
        question = "Show details for Customer ID private-reference"

        def run_model(question, *args, **kwargs):
            self.assertIn("ref_1", question)
            self.assertNotIn("private-reference", question)
            return {"answer": "Customer lookup completed."}

        with (
            patch("pms.snapshots.pms_cache.cache") as cache,
            patch("chat.orchestrator.run_chat", side_effect=run_model),
            patch("routes.chat.save_exchange", return_value={
                "conversation_id": "a9de60fd-5ee3-4720-a098-5304cc28ecfd",
                "conversation_version": 1, "saved_messages": [],
            }) as save,
        ):
            fetch = cache.return_value.adapter.return_value.fetch_customer_contact
            fetch.return_value = contact
            response = TestClient(main.app).post("/hotels/hotel-001/chat", json={
                "question": question, "snapshot_date": "2026-12-15", "save_history": True,
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.json()["customer_details"], {"status": "available", **contact})
        self.assertEqual(response.json()["saved_messages"], [])
        self.assertNotIn(contact["email"], str(save.call_args))
        fetch.assert_called_once_with("private-reference")

    def test_customer_lookup_does_not_contact_the_provider_without_property_access(self):
        main.app.dependency_overrides[main.require_user] = lambda: {"id": 1, "email": "operator@example.com"}
        self.addCleanup(main.app.dependency_overrides.pop, main.require_user, None)
        with (
            patch("pms.pms_config.authorized_property", side_effect=HTTPException(404, "PMS property not found.")),
            patch("pms.snapshots.pms_cache.cache") as cache,
            patch("chat.orchestrator.run_chat") as model,
        ):
            response = TestClient(main.app).post("/hotels/hotel-001/chat", json={
                "question": "Show details for Guest ID private-reference", "snapshot_date": "2026-12-15",
            })
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("customer_details", response.json())
        cache.assert_not_called()
        model.assert_not_called()

    def test_customer_contact_uses_strict_provider_scope_and_a_field_allowlist(self):
        from pms.providers.pms_adapter_cloudbeds import CloudbedsAdapter
        from pms.providers.pms_adapter_mews import MewsAdapter
        from pms.pms_config import PMSError

        with patch.dict("os.environ", {"TEST_PMS_TOKEN": "test", "MEWS_CLIENT_TOKEN": "test"}):
            prop = SimpleNamespace(source_id="p-one", token_env="TEST_PMS_TOKEN", secret=lambda _: "test")
            cloudbeds = CloudbedsAdapter(prop, None)
            mews = MewsAdapter(prop, None)

        fields = {"name": "Example Guest", "email": "guest@example.invalid", "phone": "555-0102"}
        for adapter, payload, field in (
            (cloudbeds, {"data": {"propertyID": "p-one", "guestID": "guest-1", "guestFirstName": "Example",
                                "guestLastName": "Guest", "guestEmail": fields["email"], "guestPhone": fields["phone"],
                                "guestDocumentNumber": "excluded"}}, "data"),
            (mews, {"Customers": [{"EnterpriseId": "p-one", "Id": "guest-1", "FirstName": "Example",
                                  "LastName": "Guest", "Email": fields["email"], "Phone": fields["phone"],
                                  "AddressId": "excluded"}]}, "Customers"),
        ):
            with self.subTest(provider=type(adapter).__name__), patch.object(adapter, "validate_connection") as validate, \
                    patch.object(adapter, "call", return_value=payload):
                self.assertEqual(adapter.fetch_customer_contact("guest-1"), fields)
                validate.assert_called_once()
                row = payload[field] if field == "data" else payload[field][0]
                row["propertyID" if field == "data" else "EnterpriseId"] = "other-property"
                with self.assertRaisesRegex(PMSError, "provider_property_mismatch"):
                    adapter.fetch_customer_contact("guest-1")

    @patch("chat.orchestrator.complete_message", side_effect=HTTPException(502, "LLM model or endpoint was not found."))
    @patch("pms.reporting.pms_queries.PMSQueries.execute")
    def test_chat_returns_provider_error_when_analysis_fails_before_any_pms_tool(self, execute, complete):
        main.app.dependency_overrides[main.require_user] = lambda: {"id": 1, "email": "test@example.com"}
        self.addCleanup(main.app.dependency_overrides.pop, main.require_user, None)
        response = TestClient(main.app).post("/hotels/hotel-001/chat", json={
            "question": "Why did business change?", "snapshot_date": "2026-11-23",
        })
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json(), {"detail": "LLM model or endpoint was not found."})
        execute.assert_not_called()

    @patch("chat.orchestrator.run_chat")
    def test_public_chat_hides_internal_trace_and_sources(self, run):
        run.return_value = {
            "answer":"22 rooms are available.",
            "model":"internal-model",
            "sources":[{"snapshot_id":1}],
            "tools_used":[{"name":"get_dashboard_kpis","arguments":{},
                           "result":{"kpis":{"roomsAvailable":22}}}],
        }
        main.app.dependency_overrides[main.require_user] = lambda: {"id":1,"email":"test@example.com"}
        try:
            response=TestClient(main.app).post("/hotels/hotel-001/chat",json={
                "question":"How many rooms are available?","snapshot_date":"2026-10-21"})
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.json(),{
                "answer":"22 rooms are available.","data_status":{},"tool_calls":[]})
        finally:
            main.app.dependency_overrides.pop(main.require_user,None)

    @patch("chat.orchestrator.run_chat")
    def test_legacy_alias_uses_same_public_format(self, run):
        run.return_value={"answer":"Context answer","tools_used":[
            {"name":"search_snapshot_context","arguments":{},"result":{"chunks":[]}}]}
        main.app.dependency_overrides[main.require_user] = lambda: {"id":1}
        try:
            response=TestClient(main.app).post("/hotels/hotel-001/chat/rag",json={
                "question":"Review","snapshot_date":"2026-10-21"})
            self.assertEqual(response.json(),{"answer":"Context answer","data_status":{},"tool_calls":[]})
        finally:
            main.app.dependency_overrides.pop(main.require_user,None)

    @patch("chat.orchestrator.run_chat")
    @patch("pms.reporting.pms_queries.PMSQueries.execute")
    def test_chat_displays_executed_tools_and_safe_pms_endpoints(self, execute, run):
        import httpx
        from pms.providers.pms_adapters import MewsAdapter
        from pms.pms_config import PMSError

        def query(name, arguments):
            if name == "get_occupancy":
                with httpx.Client(transport=httpx.MockTransport(
                    lambda request: httpx.Response(403) if request.url.path.endswith("/getAll") else
                    httpx.Response(200, json={}),
                )) as http:
                    adapter = object.__new__(MewsAdapter)
                    adapter.http = http
                    adapter.request("POST", "https://api.mews-demo.com/api/connector/v1/services/getAvailability/2024-01-22?private=secret",
                                    json={"AccessToken": "secret"})
                    with self.assertRaises(PMSError):
                        adapter.request("POST", "https://api.mews-demo.com/api/connector/v1/resources/getAll")
            return {"data": {"fresh": True}}

        def conversation(*args, tool_executor, **kwargs):
            used = [{"name": name, "result": tool_executor(name, {})}
                    for name in ("get_arrivals", "get_occupancy")]
            return {"answer": "Report ready.", "tools_used": used}

        execute.side_effect = query
        run.side_effect = conversation
        main.app.dependency_overrides[main.require_user] = lambda: {"email": "test@example.com"}
        self.addCleanup(main.app.dependency_overrides.pop, main.require_user, None)
        response = TestClient(main.app).post("/hotels/hotel-001/chat", json={
            "question": "Summarize today", "snapshot_date": "2026-11-22",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["tool_calls"], [
            {"tool": "get_arrivals", "provider": "mews", "access": "cache",
             "endpoints": ["POST /api/connector/v1/reservations/getAll/2023-06-06"], "movement": None},
            {"tool": "get_occupancy", "provider": "mews", "access": "request",
             "endpoints": ["POST /api/connector/v1/resources/getAll",
                           "POST /api/connector/v1/services/getAvailability/2024-01-22"], "movement": None},
        ])
        self.assertNotIn("secret", response.text)
        answer = response.json()["answer"]
        self.assertIn("`POST /api/connector/v1/services/getAvailability/2024-01-22` — Fetched", answer)
        self.assertIn("~~`POST /api/connector/v1/resources/getAll`~~ — Failed to fetch", answer)
        self.assertIn("`POST /api/connector/v1/reservations/getAll/2023-06-06` — Saved data", answer)

    @patch("chat.orchestrator.run_chat")
    @patch("pms.reporting.pms_queries.PMSQueries.execute")
    def test_daily_arrivals_return_model_answer_and_verified_tool_count(self, execute, run):
        execute.return_value = {"count": 59, "data": {
            "fresh": True, "complete": True, "reconciled_at": "2026-11-23T08:00:00+00:00",
        }}

        def conversation(*args, tool_executor, **kwargs):
            result = tool_executor("get_arrivals", {"start": "2026-11-23", "end": "2026-11-24"})
            return {"answer": "Scheduled arrivals: **59 reservations**.", "tools_used": [{"name": "get_arrivals", "result": result}]}

        run.side_effect = conversation
        main.app.dependency_overrides[main.require_user] = lambda: {"email": "test@example.com"}
        self.addCleanup(main.app.dependency_overrides.pop, main.require_user, None)
        response = TestClient(main.app).post("/hotels/hotel-001/chat", json={
            "question": "Please tell me the number of scheduled arrivals.", "snapshot_date": "2026-11-23",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("Scheduled arrivals: **59 reservations**.", response.json()["answer"])
        self.assertIn("Saved data", response.json()["answer"])
        self.assertEqual(response.json()["tool_calls"][0]["movement"]["count"], 59)
        self.assertEqual(response.json()["tool_calls"][0]["movement"]["start"], "2026-11-23")

    @patch('chat.orchestrator.run_chat')
    def test_scope_refusal_does_not_display_searched_endpoints(self,run):
        run.return_value={'answer':"I can only answer questions about the selected hotel's stored data.",
            'scope_refusal':True,'tools_used':[{'name':'get_rooms','result':{'record_count':20}}]}
        main.app.dependency_overrides[main.require_user]=lambda:{'id':1}
        try:
            response=TestClient(main.app).post('/hotels/real-hotel/chat',json={
                'question':'What is RAG?','snapshot_date':'2026-11-02'})
            self.assertEqual(response.json(), {'answer': "I can only answer questions about the selected hotel's stored data.", 'data_status': {}, 'tool_calls': []})
        finally:
            main.app.dependency_overrides.pop(main.require_user,None)
