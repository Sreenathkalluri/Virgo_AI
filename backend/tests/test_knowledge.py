from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4
from fastapi import HTTPException

from knowledge_base.embeddings import DIMENSIONS, EmbeddingResult
from index_knowledge import booking_profiles
from knowledge_base.knowledge import TOP_K, property_prefix, publish_knowledge, query_vector, search_knowledge


class KnowledgeTests(TestCase):
    def setUp(self):
        self.prop = SimpleNamespace(id="hotel-a", provider="mews", source_id="source-a")
        self.other = SimpleNamespace(id="hotel-b", provider="mews", source_id="source-b")

    @patch("knowledge_base.knowledge.query_vector", side_effect=HTTPException(502))
    @patch("knowledge_base.knowledge.knowledge_connection")
    def test_embedding_failure_uses_property_scoped_indexed_text(self, connect, vector):
        connection = connect.return_value.__enter__.return_value
        connection.execute.return_value.fetchone.return_value = {"exists": 1}
        connection.execute.return_value.fetchall.return_value = [
            {"document": "parking.md", "text": "Guest parking closes at midnight."},
        ]
        result = search_knowledge(self.prop, {"query": "When does guest parking close?"})
        self.assertEqual(result["data"]["retrieval"], "indexed_text")
        self.assertEqual(result["excerpts"][0]["document"], "parking.md")
        _, params = connection.execute.call_args.args
        self.assertEqual(params[1:], (property_prefix(self.prop), TOP_K))

    @patch("knowledge_base.knowledge.OpenAIEmbeddings")
    @patch("knowledge_base.knowledge.knowledge_connection")
    def test_search_uses_only_authorized_property_and_limits_results(self, connect, model):
        connection = connect.return_value.__enter__.return_value
        connection.execute.return_value.fetchone.return_value = {"exists": 1}
        connection.execute.return_value.fetchall.return_value = [
            {"document": "policy.md", "text": "Check-in begins at 3 PM."}
        ]
        model.return_value.encode.return_value = EmbeddingResult([1] * DIMENSIONS)
        result = search_knowledge(self.prop, {"query": "When is check-in?"})
        params = connection.execute.call_args.args[1]
        self.assertEqual(params[0], property_prefix(self.prop))
        self.assertEqual(params[-1], TOP_K)
        self.assertEqual(result["excerpts"][0]["document"], "policy.md")
        connection.execute.return_value.fetchone.return_value = None
        self.assertEqual(search_knowledge(self.other, {"query": "Check-in?"}),
                         {"error": "knowledge_not_indexed"})
        self.assertEqual(search_knowledge(self.prop, {"query": "check-in", "property_id": "hotel-b"}),
                         {"error": "invalid_knowledge_query"})

    @patch("knowledge_base.knowledge.knowledge_connection")
    @patch("knowledge_base.knowledge.OpenAIEmbeddings")
    def test_failed_embeddings_leave_published_corpus_untouched(self, model, connect):
        model.return_value.encode.side_effect = RuntimeError
        with self.assertRaises(RuntimeError):
            publish_knowledge(self.prop, [("policy.md", "Check in at 4 PM.")])
        connect.assert_not_called()

    def test_booking_profiles_omit_identifiers_and_use_a_separate_index(self):
        row = {"start": "2026-11-01", "end": "2026-11-03", "status": "confirmed",
               "party_size": 2, "id": "booking-secret", "guest_id": "guest-secret"}
        with patch("pms.snapshots.pms_cache.cache") as cache:
            cache.return_value.scan.return_value = ({}, [[row, row]])
            profiles = list(booking_profiles(self.prop))
            cache.return_value.scan.assert_called_once_with(self.prop, "reservations")
        self.assertEqual(len(profiles), 1)
        self.assertIn("2 nights", profiles[0][1])
        self.assertNotIn("secret", profiles[0][1])

    @patch("knowledge_base.knowledge.OpenAIEmbeddings")
    def test_fast_query_reuses_only_the_same_property_scoped_embedding(self, model):
        model.return_value.encode.return_value = EmbeddingResult([1] * DIMENSIONS)
        question = "Synthetic policy " + uuid4().hex
        query_vector(property_prefix(self.prop), question, 2.5)
        query_vector(property_prefix(self.prop), question, 2.5)
        query_vector(property_prefix(self.other), question, 2.5)
        self.assertEqual(model.return_value.encode.call_count, 2)
