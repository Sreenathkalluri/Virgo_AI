"""Exercise the real LangGraph runtime with mocked model and data services."""
import json
import unittest
from unittest.mock import MagicMock, patch
from fastapi import HTTPException
from orchestrator import GraphRuntimeUnavailable, build_chat_graph, run_chat
from pms_queries import tool_definitions


def tool_call(name='get_rooms', identifier='call-1', arguments=None):
    return {'role': 'assistant', 'content': None, 'tool_calls': [{
        'id': identifier, 'type': 'function', 'function': {
            'name': name, 'arguments': json.dumps(arguments or {})}}]}


class LangGraphTests(unittest.TestCase):
    def test_graph_contains_model_tools_response_and_conditional_routes(self):
        try:
            graph = build_chat_graph('hotel-a', '2026-11-11', tool_definitions(), MagicMock())
        except GraphRuntimeUnavailable:
            self.skipTest('Native LangGraph runtime is unavailable')
        self.assertTrue({'model', 'tools', 'respond'} <= set(graph.nodes))
        self.assertIn('tools', graph.get_graph().nodes)

    @patch('orchestrator.build_chat_graph', side_effect=GraphRuntimeUnavailable)
    @patch('orchestrator.complete_message')
    def test_missing_native_runtime_preserves_scoped_tool_round_trip(self, complete, graph):
        complete.side_effect = [
            (tool_call('get_arrivals', arguments={'start': '2026-11-11', 'end': '2026-11-12'}), 'test'),
            ({'role': 'assistant', 'content': 'Two arrivals.'}, 'test'),
        ]
        executor = MagicMock(return_value={'count': 2, 'data': {'fresh': True}})
        definitions = [{'type': 'function', 'function': {'name': 'get_arrivals'}}]
        result = run_chat('Arrivals?', 'hotel-a', '2026-11-11',
                          tool_executor=executor, definitions=definitions)
        self.assertEqual(result['answer'], 'Two arrivals.')
        executor.assert_called_once_with('get_arrivals', {'start': '2026-11-11', 'end': '2026-11-12'})
        sent = json.loads(complete.call_args.args[0][-1]['content'])
        self.assertEqual(sent['hotel_id'], 'hotel-a')
        self.assertEqual(sent['result'], executor.return_value)
        graph.assert_called_once()

    @patch('orchestrator.complete_message')
    def test_property_routing_preserves_provided_definitions(self, complete):
        definitions = [{'type': 'function', 'function': {'name': 'get_room_inventory'}}]
        complete.side_effect = [(tool_call('get_room_inventory'), 'test'),
            ({'role': 'assistant', 'content': '12 rooms.'}, 'test')]
        executor = MagicMock(return_value={'record_count': 12})
        result = run_chat('Inventory?', 'mews-property-a', '2026-11-11',
                          definitions=definitions, tool_executor=executor)
        self.assertEqual(complete.call_args_list[0].kwargs['tools'], definitions)
        executor.assert_called_once_with('get_room_inventory', {})
        self.assertEqual(result['answer'], '12 rooms.')

    @patch('orchestrator.complete_message')
    def test_requests_have_independent_scope_messages_and_traces(self, complete):
        seen = []
        def respond(messages, **kwargs):
            scope = messages[0]['content'].split('Selected hotel: ')[1].split('.')[0]
            if messages[-1]['role'] == 'user':
                self.assertFalse(any(item['role'] == 'tool' for item in messages))
                return tool_call(), 'test'
            wrapper = json.loads(messages[-1]['content'])
            self.assertEqual(wrapper['hotel_id'], scope)
            seen.append(scope)
            return {'role': 'assistant', 'content': scope}, 'test'
        complete.side_effect = respond
        for hotel in ('hotel-a', 'hotel-b'):
            result = run_chat('Rooms?', hotel, '2026-11-11',
                              tool_executor=MagicMock(return_value={'record_count': 12}))
            self.assertEqual(len(result['tools_used']), 1)
            self.assertEqual(result['answer'], hotel)
        self.assertEqual(seen, ['hotel-a', 'hotel-b'])

    @patch('orchestrator.complete_message')
    def test_duplicate_call_id_does_not_execute_twice(self, complete):
        complete.side_effect = [(tool_call(), 'test'), (tool_call(), 'test')]
        executor = MagicMock(return_value={})
        with self.assertRaises(HTTPException):
            run_chat('Rooms?', 'hotel-a', '2026-11-11', tool_executor=executor)
        executor.assert_called_once()

    @patch('orchestrator.complete_message')
    def test_tool_budget_forces_final_model_response(self, complete):
        message = tool_call()
        message['tool_calls'] *= 11
        complete.return_value = message, 'test'
        executor = MagicMock()
        with self.assertRaises(HTTPException):
            run_chat('Rooms?', 'hotel-a', '2026-11-11', tool_executor=executor)
        executor.assert_not_called()

    @patch('orchestrator.complete_message')
    def test_large_result_is_reported_without_truncating_into_fake_facts(self, complete):
        complete.side_effect = [(tool_call(), 'test'),
            ({'role': 'assistant', 'content': 'Please narrow the date range.'}, 'test')]
        result = run_chat('Rooms?', 'hotel-a', '2026-11-11',
                          tool_executor=MagicMock(return_value={'text': 'x' * 60001}))
        self.assertIn('error', result['tools_used'][0]['result'])

    @patch('orchestrator.complete_message')
    def test_model_error_is_not_retried(self, complete):
        complete.side_effect = HTTPException(429, 'Limit reached')
        with self.assertRaises(HTTPException) as caught:
            run_chat('Rooms?', 'hotel-a', '2026-11-11', tool_executor=MagicMock())
        self.assertEqual(caught.exception.status_code, 429)
        complete.assert_called_once()

    @patch('orchestrator.complete_message')
    def test_timeout_returns_retrieved_metrics_without_another_model_call(self, complete):
        complete.side_effect = [(tool_call('get_room_inventory'), 'test'), HTTPException(504)]
        executor = MagicMock(return_value={'record_count': 12, 'data': {'fresh': True, 'complete': True}})
        result = run_chat('Show hotel inventory', 'hotel-a', '2026-11-11', tool_executor=executor)
        self.assertIn('Room resources: **12**', result['answer'])
        self.assertEqual(result['tools_used'][0]['result']['record_count'], 12)
        self.assertEqual(complete.call_count, 2)

    @patch('orchestrator.complete_message')
    def test_financial_results_are_rendered_as_an_answer_after_synthesis_timeout(self, complete):
        complete.side_effect = [
            (tool_call('calculate_revenue', arguments={'start': '2026-12-02', 'end': '2026-12-03'}), 'test'),
            HTTPException(504),
        ]
        result = run_chat('Show revenue details', 'hotel-a', '2026-12-02', tool_executor=MagicMock(return_value={
            'totals': {'GBP': '1498.65'}, 'count': 3, 'basis': 'consumed_net_order_items',
            'data': {'fresh': True, 'complete': True},
        }))
        self.assertTrue(result['answer'].startswith('Revenue for 2026-12-02 was **GBP 1,498.65**.'))
        self.assertIn('**3** matching entries.', result['answer'])
        self.assertIn('Net revenue from consumed order items.', result['answer'])
        self.assertNotIn('timed out', result['answer'])

    @patch('orchestrator.build_chat_graph', side_effect=GraphRuntimeUnavailable)
    @patch('orchestrator.complete_message', side_effect=HTTPException(504))
    def test_timeout_before_retrieval_returns_retry_guidance(self, complete, graph):
        executor = MagicMock()
        result = run_chat('Show hotel inventory', 'hotel-a', '2026-11-11', tool_executor=executor)
        self.assertIn('Ask for one hotel metric or one date', result['answer'])
        self.assertEqual(result['tools_used'], [])
        executor.assert_not_called()
