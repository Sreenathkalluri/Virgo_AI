"""Verify direct pgvector-backed chat can answer in one model request."""
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fastapi import HTTPException

from chat_knowledge import answer_from_knowledge, knowledge_intent
from main import chat
from routes.chat import ChatRequest


class ChatKnowledgeTests(TestCase):
    def test_policy_question_preloads_sources_and_uses_one_completion(self):
        prop = SimpleNamespace(id="hotel", timezone=None)
        request = ChatRequest(question="What is the check-in time?", snapshot_date="2026-12-02",
                              history=[{"role": "user", "text": "How many arrivals today?"}])
        results = {"data": {"available": True, "matches": 1},
                   "excerpts": [{"document": "check-in.md", "text": "Check-in begins at 3 PM."}]}
        with (
            patch("pms_config.authorized_property", return_value=prop),
            patch("chat_knowledge.search_knowledge", return_value=results) as search,
            patch("chat_knowledge.complete_message",
                  return_value=({"content": "Check-in starts at 3 PM."}, "model")) as complete,
            patch("orchestrator.run_chat") as workflow,
        ):
            result = chat(prop.id, request, {"email": "operator@example.com"})
        self.assertIn("3 PM", result["answer"])
        self.assertEqual(result["data_status"]["search_hotel_knowledge"]["matches"], 1)
        workflow.assert_not_called()
        search.assert_called_once_with(prop, {"query": request.question}, corpus="knowledge", embedding_timeout=2.5)
        complete.assert_called_once()
        self.assertLessEqual(complete.call_args.kwargs["timeout"], 6)
        self.assertIn("check-in.md", complete.call_args.args[0][1]["content"])

    def test_summary_timeout_preserves_retrieved_excerpt(self):
        results = {"data": {"available": True, "matches": 1},
                   "excerpts": [{"document": "policy.md", "text": "Check-in begins at 3 PM."}]}
        with (
            patch("chat_knowledge.search_knowledge", return_value=results),
            patch("chat_knowledge.complete_message", side_effect=HTTPException(504)),
        ):
            result = answer_from_knowledge(object(), "Check-in policy?", "knowledge")
        self.assertIn("Check-in begins at 3 PM.", result["answer"])
        self.assertFalse(result["data_status"]["search_hotel_knowledge"]["summary_available"])

    def test_structured_and_exact_booking_questions_stay_out_of_vector_fast_path(self):
        self.assertIsNone(knowledge_intent("How many bookings today?"))
        self.assertIsNone(knowledge_intent("Show me Reservation ID 123"))
        self.assertIsNone(knowledge_intent("What is the policy?"))
        self.assertEqual(knowledge_intent("Find similar bookings for three-night stays."), "bookings")
