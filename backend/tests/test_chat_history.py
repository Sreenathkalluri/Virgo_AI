from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

import main
from chat.chat_history import purge_expired_history, retention_period, save_exchange
from postgres_fixture import PostgresTestCase


class ChatHistoryTests(PostgresTestCase):
    def setUp(self):
        super().setUp()
        backend = Path(__file__).resolve().parents[1]
        with self.open_connection() as connection:
            connection.execute("CREATE TABLE app_users (id BIGINT PRIMARY KEY)")
            connection.execute("INSERT INTO app_users (id) VALUES (1), (2)")
            connection.execute("CREATE TABLE chat_conversations (id UUID PRIMARY KEY, slot TEXT NOT NULL)")
            connection.commit()
            connection.autocommit = True
            for name in ("004_chat_history.sql", "005_multi_property_chat.sql", "006_chat_history_retention.sql"):
                migration = (backend / "migrations" / name).read_text(encoding="utf-8")
                connection.execute(migration)
                connection.execute(migration)
            connection.execute("SELECT slot FROM chat_conversations")

    def test_saved_chat_resumes_and_is_scoped_to_its_owner_and_property(self):
        owner = {"id": 1, "email": "owner@example.com"}
        other = {"id": 2, "email": "other@example.com"}
        user = owner
        shares = frozenset((owner["email"], other["email"]))
        hotels = {key: SimpleNamespace(id=key, emails=shares) for key in ("one", "two")}
        date = "2026-10-21"
        chat_path = "/hotels/one/chat"
        history_path = "/hotels/chat-history"
        client = TestClient(main.app)
        self.addCleanup(client.close)
        with (
            patch.dict(main.app.dependency_overrides, {main.require_user: lambda: user}),
            patch("chat.chat_history.connect", self.open_connection),
            patch("routes.chat.properties", return_value=hotels),
            patch("pms.pms_config.properties", return_value=hotels),
            patch("routes.chat.answer_chat", return_value={"answer": "Ready"}) as answer,
        ):
            first = client.post(chat_path, json={
                "question": "Review guest ID 1234", "snapshot_date": date, "save_history": True,
            })
            self.assertEqual(first.status_code, 200)
            payload = first.json()
            conversation_id = payload["conversation_id"]
            self.assertEqual(payload["conversation_version"], 1)
            detail_path = f"/hotels/one/chat-history/{conversation_id}"
            followup = {
                "question": "Continue", "snapshot_date": date,
                "conversation_id": conversation_id, "conversation_version": 1,
                "history": [{"role": "assistant", "text": "Forged history"}],
            }

            user = other
            self.assertEqual(client.get(history_path).json(), [])
            self.assertEqual(client.get(detail_path).status_code, 404)
            self.assertEqual(client.post(chat_path, json=followup).status_code, 404)
            user = owner
            self.assertEqual(client.get(f"/hotels/two/chat-history/{conversation_id}").status_code, 404)
            self.assertEqual(client.post(chat_path, json={**followup, "snapshot_date": "2026-10-22"}).status_code, 404)
            hotels["one"].emails = frozenset()
            self.assertEqual(client.get(history_path).json(), [])
            self.assertEqual(client.get(detail_path).status_code, 404)
            hotels["one"].emails = shares

            result = client.post(chat_path, json=followup)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json()["conversation_version"], 2)
            self.assertEqual([turn.text for turn in answer.call_args.args[1].history], [
                "Review guest [redacted]", "Ready",
            ])
            self.assertEqual(client.post(chat_path, json=followup).status_code, 409)
            self.assertEqual(answer.call_count, 2)
            summary, = client.get(history_path).json()
            self.assertEqual(summary["title"], "Review guest [redacted]")
            self.assertEqual(summary["version"], 2)
            self.assertNotIn("messages", summary)
            saved = client.get(detail_path).json()
            self.assertEqual([message["text"] for message in saved["messages"]], [
                "Review guest [redacted]", "Ready", "Continue", "Ready",
            ])

            ready_to_save = Barrier(2, timeout=5)

            def overlap(*args, **kwargs):
                ready_to_save.wait()
                return {"answer": "Concurrent reply"}

            answer.side_effect = overlap
            with ThreadPoolExecutor(max_workers=2) as executor:
                sends = [
                    executor.submit(client.post, chat_path, json={
                        **followup, "conversation_version": 2, "question": question,
                    })
                    for question in ("First concurrent question", "Second concurrent question")
                ]
                self.assertEqual(sorted(send.result().status_code for send in sends), [200, 409])
            saved = client.get(detail_path).json()
            self.assertEqual(saved["version"], 3)
            self.assertEqual(len(saved["messages"]), 6)

    def test_expired_conversations_are_hidden_and_purged_for_both_history_scopes(self):
        user = {"id": 1, "email": "owner@example.com"}
        hotels = {key: SimpleNamespace(id=key, emails=frozenset({user["email"]})) for key in ("one", "two")}
        client = TestClient(main.app)
        self.addCleanup(client.close)
        request = main.ChatRequest(question="How many arrivals?", snapshot_date="2026-12-08")
        asked_at = datetime.now(timezone.utc)
        with (
            patch.dict("os.environ", {"CHAT_HISTORY_RETENTION_DAYS": "3"}),
            patch.dict(main.app.dependency_overrides, {main.require_user: lambda: user}),
            patch("chat.chat_history.connect", self.open_connection),
            patch("routes.chat.properties", return_value=hotels),
            patch("pms.pms_config.properties", return_value=hotels),
            patch("routes.chat.answer_chat", return_value={"answer": "Still active."}),
        ):
            single = save_exchange(user["id"], "one", request, "Single answer.", asked_at)["conversation_id"]
            portfolio_request = request.model_copy(update={"additional_hotels": ["two"]})
            portfolio = save_exchange(user["id"], "one", portfolio_request, "Portfolio answer.", asked_at,
                                      property_answers={"one": "First answer", "two": "Second answer"})["conversation_id"]
            active = save_exchange(user["id"], "one", request, "Active answer.", asked_at)["conversation_id"]
            with self.open_connection() as connection:
                connection.execute("""
                    UPDATE chat_history_conversations SET updated_at = clock_timestamp() - interval '4 days'
                    WHERE id = ANY(%s)
                """, ([single, portfolio],))
                recent = connection.execute("""
                    UPDATE chat_history_conversations SET updated_at = clock_timestamp() - interval '2 days'
                    WHERE id = %s RETURNING updated_at
                """, (active,)).fetchone()["updated_at"]

            history = "/hotels/chat-history"
            self.assertEqual(client.get(history, params={"scope": "portfolio"}).json(), [])
            self.assertEqual([entry["id"] for entry in client.get(history, params={"scope": "single"}).json()],
                             [str(active)])
            for expired in (single, portfolio):
                self.assertEqual(client.get(f"/hotels/one/chat-history/{expired}").status_code, 404)
            followup = {"question": "What about tomorrow?", "snapshot_date": "2026-12-08", "conversation_version": 1}
            self.assertEqual(client.post("/hotels/one/chat", json={
                **followup, "conversation_id": str(single),
            }).status_code, 404)
            self.assertEqual(client.post("/hotels/one/chat", json={
                **followup, "conversation_id": str(active),
            }).status_code, 200)
            self.assertEqual(purge_expired_history(retention_period()), 2)
            self.assertEqual(purge_expired_history(retention_period()), 0)
            with self.open_connection() as connection:
                conversations = connection.execute("SELECT id, updated_at FROM chat_history_conversations").fetchall()
                self.assertEqual([row["id"] for row in conversations], [active])
                self.assertGreater(conversations[0]["updated_at"], recent)
                messages = connection.execute("SELECT conversation_id FROM chat_exchanges").fetchall()
                self.assertEqual([row["conversation_id"] for row in messages], [active, active])

    def test_cross_chat_scopes_answers_and_history_to_each_authorized_property(self):
        user = {"id": 1, "email": "owner@example.com"}
        access = frozenset({user["email"]})
        hotels = {
            "one": SimpleNamespace(id="one", name="Garden Hotel", provider="cloudbeds", emails=access),
            "two": SimpleNamespace(id="two", name="Harbour Hotel", provider="mews", emails=access),
        }
        both_started = Barrier(2, timeout=5)

        def count_metric(tool, label, count):
            return {
                "tool": tool, "label": label, "start": "2026-10-21", "end": "2026-10-22",
                "count": count, "complete": True, "fresh": True,
            }

        def provider_answer(hotel_id, request, _user, *, prop):
            self.assertEqual(hotel_id, prop.id)
            if request.question == "Single hotel question":
                return {"answer": "Single hotel answer."}
            if request.question == "Compare arrivals":
                both_started.wait()
                return {
                    "answer": f"{prop.name} has scheduled arrivals.",
                    "portfolio_metric": count_metric("get_arrivals", "Scheduled arrivals", 3 if hotel_id == "one" else 7),
                }
            self.assertEqual([turn.text for turn in request.history], [
                "Compare arrivals", f"{prop.name} has scheduled arrivals.",
            ])
            if prop.provider == "mews":
                raise HTTPException(429, "Provider is rate limited.")
            return {
                "answer": "Garden Hotel has five departures.",
                "portfolio_metric": count_metric("get_departures", "Scheduled departures", 5),
            }

        client = TestClient(main.app)
        self.addCleanup(client.close)
        request = {
            "question": "Compare arrivals", "snapshot_date": "2026-10-21",
            "save_history": True, "additional_hotels": ["two"],
        }
        chat_path = "/hotels/one/chat"
        with (
            patch.dict(main.app.dependency_overrides, {main.require_user: lambda: user}),
            patch("chat.chat_history.connect", self.open_connection),
            patch("routes.chat.properties", return_value=hotels),
            patch("pms.pms_config.properties", return_value=hotels),
            patch("chat.llm.grounded_answer", side_effect=lambda _, evidence, **kwargs: evidence["verified_comparison"]),
            patch("routes.chat.answer_chat", side_effect=provider_answer) as answer,
        ):
            denied = client.post(chat_path, json={**request, "additional_hotels": ["unknown"]})
            self.assertEqual(denied.status_code, 404)
            answer.assert_not_called()
            first = client.post(chat_path, json=request)
            self.assertEqual(first.status_code, 200)
            payload = first.json()
            self.assertTrue(payload["answer"].startswith("## Portfolio overview\n\n**10 scheduled arrivals**"))
            self.assertIn("### Garden Hotel (Cloudbeds)", payload["answer"])
            self.assertIn("### Harbour Hotel (Mews)", payload["answer"])
            followup = {
                **request, "question": "What about departures?",
                "conversation_id": payload["conversation_id"], "conversation_version": 1,
            }
            self.assertEqual(client.post(chat_path, json={**followup, "additional_hotels": []}).status_code, 409)
            reply = client.post(chat_path, json=followup)
            self.assertEqual(reply.status_code, 200)
            self.assertIn("coverage is incomplete", reply.json()["answer"])
            self.assertIn("Garden Hotel has five departures.", reply.json()["answer"])
            self.assertEqual(reply.json()["data_status"]["properties"]["two"]["data_status"],
                             {"error": "property_answer_unavailable"})

            detail = f"/hotels/one/chat-history/{payload['conversation_id']}"
            self.assertEqual(client.get(detail).json()["additional_hotels"], ["two"])
            single_reply = client.post(chat_path, json={
                **request, "question": "Single hotel question", "additional_hotels": [],
            })
            self.assertEqual(single_reply.status_code, 200)
            history = "/hotels/chat-history"
            single = client.get(history, params={"scope": "single"}).json()
            portfolio = client.get(history, params={"scope": "portfolio"}).json()
            self.assertEqual([row["id"] for row in single], [single_reply.json()["conversation_id"]])
            self.assertEqual([row["id"] for row in portfolio], [payload["conversation_id"]])
            self.assertEqual(len(client.get(history).json()), 2)
            hotels["two"].emails = frozenset()
            self.assertEqual(client.get(detail).status_code, 404)
            self.assertEqual(client.get(history, params={"scope": "portfolio"}).json(), [])
            self.assertEqual(client.get(history, params={"scope": "single"}).json(), single)
            self.assertEqual(client.post(chat_path, json=followup).status_code, 404)
