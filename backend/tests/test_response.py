import unittest
from types import SimpleNamespace
from datetime import timezone
from unittest.mock import patch

from fastapi.testclient import TestClient
import main


class ResponseTests(unittest.TestCase):
    def setUp(self):
        def authorize(property_id, user):
            return SimpleNamespace(id=property_id, timezone=timezone.utc, provider="mews")

        for mock in (patch("pms_config.authorized_property", side_effect=authorize),
                     patch("pms_cache.cache")):
            mock.start()
            self.addCleanup(mock.stop)

    @patch("orchestrator.run_chat")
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

    @patch("orchestrator.run_chat")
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

    @patch("orchestrator.run_chat")
    @patch("pms_queries.PMSQueries.execute")
    def test_chat_displays_executed_tools_and_safe_pms_endpoints(self, execute, run):
        import httpx
        from pms_adapters import MewsAdapter
        from pms_config import PMSError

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

    @patch("orchestrator.run_chat")
    @patch("pms_queries.PMSQueries.execute")
    def test_daily_arrivals_use_exact_tool_count_instead_of_model_count(self, execute, run):
        execute.return_value = {"count": 59, "data": {
            "fresh": True, "complete": True, "reconciled_at": "2026-11-23T08:00:00+00:00",
        }}

        def conversation(*args, tool_executor, **kwargs):
            result = tool_executor("get_arrivals", {"start": "2026-11-23", "end": "2026-11-24"})
            return {"answer": "Arrivals: 58", "tools_used": [{"name": "get_arrivals", "result": result}]}

        run.side_effect = conversation
        main.app.dependency_overrides[main.require_user] = lambda: {"email": "test@example.com"}
        self.addCleanup(main.app.dependency_overrides.pop, main.require_user, None)
        response = TestClient(main.app).post("/hotels/hotel-001/chat", json={
            "question": "Please tell me the number of scheduled arrivals.", "snapshot_date": "2026-11-23",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["answer"],
            "Scheduled arrivals for 2026-11-23: **59 reservations**.\n\n"
            "This counts reservations scheduled to check in that day.\n\n"
            "**Sources:** Mews PMS. **Period:** 2026-11-23.\n\n"
            "## PMS API checks\n\n"
            "- `POST /api/connector/v1/reservations/getAll/2023-06-06` — Saved data",
        )
        self.assertEqual(response.json()["tool_calls"][0]["movement"]["count"], 59)
        self.assertEqual(response.json()["tool_calls"][0]["movement"]["start"], "2026-11-23")

    @patch('orchestrator.run_chat')
    def test_scope_refusal_does_not_display_searched_endpoints(self,run):
        run.return_value={'answer':"I can only answer questions about the selected hotel's stored data.",
            'scope_refusal':True,'tools_used':[{'name':'get_rooms','result':{'record_count':20}}]}
        main.app.dependency_overrides[main.require_user]=lambda:{'id':1}
        try:
            response=TestClient(main.app).post('/hotels/real-hotel/chat',json={
                'question':'What is RAG?','snapshot_date':'2026-11-02'})
            self.assertEqual(response.json(), {'answer': "I can only answer questions about the selected hotel's operations.", 'data_status': {}, 'tool_calls': []})
        finally:
            main.app.dependency_overrides.pop(main.require_user,None)
