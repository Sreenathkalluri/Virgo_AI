import json
import unittest
from unittest.mock import MagicMock, patch
from fastapi import HTTPException
from chat.orchestrator import run_chat



def call(name,args=None,identifier="c1"):
    return {"role":"assistant","content":None,"tool_calls":[{
        "id":identifier,"type":"function","function":{
            "name":name,"arguments":json.dumps(args or {})}}]}


class ToolTests(unittest.TestCase):
    @patch("chat.orchestrator.complete_message")
    def test_selection_before_executor_and_tool_result_roundtrip(self,complete):
        executor=MagicMock(return_value={
            "average":82.7,"source":{"snapshot_id":1,"hotel_id":"hotel-001","snapshot_date":"2026-10-21"}})
        def first(*args,**kwargs):
            executor.assert_not_called()
            return call("calculate_revenue",{"start":"2026-10-01","end":"2026-11-01"}),"test"
        complete.side_effect=[first,]  # Replaced below with a callable sequence.
        count=0
        def response(*args,**kwargs):
            nonlocal count
            count+=1
            if count==1: return first(*args,**kwargs)
            self.assertTrue(any(m["role"]=="tool" for m in args[0]))
            return {"role":"assistant","content":"82.7%"},"test"
        complete.side_effect=response
        result=run_chat("Average?","hotel-001","2026-10-21",tool_executor=executor)
        self.assertEqual(result["answer"], "82.7%")
        executor.assert_called_once()

    @patch("chat.orchestrator.complete_message")
    def test_unrelated_question_never_connects(self,complete):
        complete.return_value=({"role":"assistant","content":"I answer hotel questions."},"test")
        executor=MagicMock()
        run_chat("Tell a joke","hotel-001","2026-10-21",tool_executor=executor)
        executor.assert_not_called()

    @patch("chat.orchestrator.complete_message")
    def test_general_question_uses_the_model_without_hotel_tools(self,complete):
        executor=MagicMock()
        for question in ("What is AI?", "What is Gen-AI?", "Write Python code"):
            with self.subTest(question=question):
                complete.return_value=({"role":"assistant","content":"An unchecked general answer."},"test")
                result=run_chat(question,"hotel-001","2026-10-21",tool_executor=executor)
                self.assertEqual(result["answer"], "An unchecked general answer.")
        executor.assert_not_called()

    @patch("chat.orchestrator.complete_message")
    def test_limits(self,complete):
        complete.side_effect=[(call("get_operational_occupancy",identifier=f"c{i}"),"test") for i in range(5)]
        with self.assertRaises(HTTPException):
            run_chat("Review","hotel-001","2026-10-21",tool_executor=MagicMock(return_value={}))
        self.assertEqual(complete.call_args.kwargs["tool_choice"],"none")

    @patch('chat.orchestrator.complete_message')
    def test_scope_refusal_after_search_is_short(self,complete):
        complete.side_effect=[(call('search_hotel_knowledge',{'query':'RAG'}),'test'),
            ({'role':'assistant','content':"I can only answer questions supported by this property's imported Cloudbeds data. I searched for RAG."},'test')]
        result=run_chat('What is RAG?','real-hotel','2026-11-02',tool_executor=MagicMock(
            return_value={'chunks':[{'text':'irrelevant room','source':{'endpoint':'getRooms'}}]}))
        self.assertIn("this property's imported Cloudbeds data", result["answer"])
        self.assertTrue(result['scope_refusal'])
        self.assertEqual(len(result['tools_used']),1)

    @patch('chat.orchestrator.complete_message')
    def test_missing_hotel_data_is_not_normalized_to_scope_refusal(self,complete):
        complete.side_effect=[(call('get_operational_occupancy'),'test'),
            ({'role':'assistant','content':'No imported dashboard exists for this date.'},'test')]
        result=run_chat('Guests in house?','real-hotel','2026-11-01',tool_executor=MagicMock(
            return_value={'error':'No dashboard'}))
        self.assertFalse(result['scope_refusal'])
        self.assertEqual(result['answer'],'No imported dashboard exists for this date.')
