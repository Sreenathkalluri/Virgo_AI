import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from knowledge_base.embeddings import OpenAIEmbeddings, DIMENSIONS, MODEL
from fastapi import HTTPException


class EmbeddingTests(unittest.TestCase):
    def response(self, vectors):
        return {"model":MODEL,"data":[{"index":i,"embedding":v} for i,v in enumerate(vectors)]}

    @patch.dict("os.environ",{"LLM_API_KEY":"test","EMBEDDING_API_KEY":""})
    @patch("knowledge_base.embeddings.urlopen")
    def test_single_query_and_payload(self,send):
        send.return_value.__enter__.return_value=io.BytesIO(json.dumps(
            self.response([[0.1]*DIMENSIONS])).encode())
        vector=OpenAIEmbeddings().encode("Question").tolist()
        self.assertEqual(len(vector),1536)
        self.assertAlmostEqual(sum(v*v for v in vector),1)
        payload=json.loads(send.call_args.args[0].data)
        self.assertEqual(payload["model"],MODEL)
        self.assertEqual(payload["dimensions"],1536)
        self.assertEqual(payload["input"],["Question"])

    @patch.dict("os.environ",{"LLM_API_KEY":"test"})
    @patch("knowledge_base.embeddings.urlopen")
    def test_response_order_preserved(self,send):
        first=[0.0]*DIMENSIONS; first[0]=1.0
        second=[0.0]*DIMENSIONS; second[1]=1.0
        result=self.response([first,second]); result["data"].reverse()
        send.return_value.__enter__.return_value=io.BytesIO(json.dumps(result).encode())
        vectors=OpenAIEmbeddings().encode(["A","B"]).tolist()
        self.assertEqual(vectors,[first,second])

    @patch.dict("os.environ",{"LLM_API_KEY":"test"})
    @patch("knowledge_base.embeddings.BATCH_SIZE",2)
    @patch("knowledge_base.embeddings.urlopen")
    def test_batches(self,send):
        responses=[self.response([[0.1]*DIMENSIONS]*2),self.response([[0.1]*DIMENSIONS])]
        def respond(*args,**kwargs):
            from unittest.mock import MagicMock
            context=MagicMock()
            context.__enter__.return_value=io.BytesIO(json.dumps(responses.pop(0)).encode())
            return context
        send.side_effect=respond
        self.assertEqual(len(OpenAIEmbeddings().encode(["A","B","C"]).tolist()),3)
        self.assertEqual(send.call_count,2)

    @patch.dict("os.environ",{"LLM_API_KEY":"test"})
    @patch("knowledge_base.embeddings.urlopen")
    def test_wrong_dimensions_rejected(self,send):
        send.return_value.__enter__.return_value=io.BytesIO(json.dumps(
            self.response([[0.1]*384])).encode())
        with self.assertRaises(HTTPException):
            OpenAIEmbeddings().encode("Question")

    @patch.dict("os.environ",{"LLM_API_KEY":"","EMBEDDING_API_KEY":""})
    @patch("knowledge_base.embeddings.urlopen")
    def test_missing_key_never_calls_provider(self,send):
        with self.assertRaises(HTTPException):
            OpenAIEmbeddings().encode("Question")
        send.assert_not_called()

    @patch.dict("os.environ",{"LLM_API_KEY":"test"})
    @patch("knowledge_base.embeddings.urlopen")
    def test_quota_error_is_actionable(self,send):
        send.side_effect=HTTPError("redacted",429,"quota",{},None)
        with self.assertRaises(HTTPException) as caught:
            OpenAIEmbeddings().encode("Question")
        self.assertEqual(caught.exception.status_code,429)

    @patch("knowledge_base.embeddings.urlopen")
    def test_blank_input_never_calls_provider(self,send):
        with self.assertRaises(ValueError):
            OpenAIEmbeddings().encode(" ")
        send.assert_not_called()
