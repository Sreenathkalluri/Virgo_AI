import io
import unittest
from types import SimpleNamespace
from datetime import timezone
from unittest.mock import patch
import main
import chat.llm as llm
from fastapi import HTTPException
from pydantic import ValidationError


class ChatTests(unittest.TestCase):

    def test_portfolio_last_week_revenue_uses_saved_financials_and_the_model(self):
        from datetime import datetime

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, zone):
                return cls(2026, 12, 15, 12, tzinfo=zone)

        hotels = {
            "one": SimpleNamespace(id="one", name="Hotel A", provider="cloudbeds", timezone=timezone.utc),
            "two": SimpleNamespace(id="two", name="Hotel B", provider="mews", timezone=timezone.utc),
        }
        request = main.ChatRequest(question="what was the revenue in the last week ?",
                                   snapshot_date="2026-12-15", additional_hotels=["two"])
        result = {"totals": {"USD": "125.50"}, "data": {"complete": True, "fresh": True}}
        with (
            patch("chat.chat_daily_metrics.datetime", FixedDateTime),
            patch("pms.pms_config.authorized_property", side_effect=lambda hotel, _: hotels[hotel]),
            patch("pms.snapshots.pms_cache.cache"),
            patch("pms.reporting.pms_queries.PMSQueries.execute", return_value=result) as execute,
            patch("chat.orchestrator.run_chat") as analysis,
            patch("chat.llm.grounded_answer", side_effect=[
                "Hotel A model reply.", "Hotel B model reply.", "Model-generated portfolio summary.",
            ]) as summary,
        ):
            response = main.chat("one", request, {})
        self.assertEqual(execute.call_count, 2)
        for call in execute.call_args_list:
            self.assertEqual(call.args, ("calculate_revenue", {"start": "2026-12-07", "end": "2026-12-14"}))
        self.assertIn("Model-generated portfolio summary.", response["answer"])
        self.assertEqual(summary.call_count, 3)
        evidence = summary.call_args.args[1]["verified_comparison"]
        self.assertIn("| Hotel A (Cloudbeds) | 2026-12-07 through 2026-12-13 | USD 125.50 |", evidence)
        self.assertIn("| Hotel B (Mews) | 2026-12-07 through 2026-12-13 | USD 125.50 |", evidence)
        analysis.assert_not_called()


    def test_portfolio_returns_a_shared_provider_error_once(self):
        from routes.chat import answer_across_properties

        hotels = [SimpleNamespace(id="one", name="Hotel A", provider="cloudbeds"),
                  SimpleNamespace(id="two", name="Hotel B", provider="mews")]
        request = main.ChatRequest(question="Why was business different?", snapshot_date="2026-12-15")
        def provider_failure(*args, **kwargs):
            raise HTTPException(502, "Could not reach the LLM provider.")

        with patch("routes.chat.answer_chat", side_effect=provider_failure):
            with self.assertRaises(HTTPException) as raised:
                answer_across_properties(hotels, request, {}, {}, [])
        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(raised.exception.detail, "Could not reach the LLM provider.")

    def test_portfolio_compound_counts_use_one_table_and_withhold_partial_totals(self):
        from chat.chat_portfolio import portfolio_overview

        def metric(tool, label, count, complete=True):
            return {"tool": tool, "label": label, "count": count, "complete": complete,
                    "fresh": True, "start": "2026-12-07", "end": "2026-12-14"}

        result = portfolio_overview("Show arrivals and departures", [
            {"name": "Hotel A", "provider": "Mews", "metrics": [
                metric("get_arrivals", "Scheduled arrivals", 3), metric("get_departures", "Scheduled departures", 4),
            ]},
            {"name": "Hotel B", "provider": "Cloudbeds", "metrics": [
                metric("get_arrivals", "Scheduled arrivals", 0), metric("get_departures", "Scheduled departures", 2, False),
            ]},
        ])
        self.assertTrue(result.startswith("The PMS data shows **3 scheduled arrivals** across the 2 selected properties."))
        self.assertIn("A combined total is unavailable for scheduled departures.", result)
        self.assertIn("**Period:** 2026-12-07 through 2026-12-13.", result)
        self.assertEqual(result.count("| Property |"), 1)
        self.assertIn("| Hotel B (Cloudbeds) | 0 | 2 (partial) |", result)
        self.assertIn("| **Total across selected properties** | **3** | Unavailable |", result)

    def test_named_pms_routes_to_its_authorized_hotel_and_starts_new_history(self):
        user = {"id": 1, "email": "owner@example.com"}
        access = frozenset({user["email"]})
        mews = SimpleNamespace(id="one", provider="mews", timezone=timezone.utc, emails=access)
        cloudbeds = SimpleNamespace(id="two", provider="cloudbeds", timezone=timezone.utc, emails=access)
        registry = {prop.id: prop for prop in (mews, cloudbeds)}
        request = main.ChatRequest(
            question="How many arrivals and departures in Cloudbeds in this week?",
            snapshot_date="2026-12-08", save_history=True,
            conversation_id="f9bf0c7d-6f46-4f3f-8cdf-9640aa01ffe5", conversation_version=2,
        )
        with (
            patch("pms.pms_config.properties", return_value=registry),
            patch("routes.chat.properties", return_value=registry),
            patch("routes.chat.load_conversation") as load,
            patch("routes.chat.save_exchange", return_value={}) as save,
            patch("pms.snapshots.pms_cache.cache"),
            patch("pms.reporting.pms_queries.PMSQueries.execute", side_effect=[
                {"count": 3, "data": {"available": True, "complete": True, "fresh": True}},
                {"count": 5, "data": {"available": True, "complete": True, "fresh": True}},
            ]) as execute,
            patch("chat.orchestrator.run_chat") as model,
            patch("chat.llm.grounded_answer", return_value="**3** arrivals and **5** departures. Source: Cloudbeds PMS."),
        ):
            reply = main.chat(mews.id, request, user)
            self.assertEqual(reply["routed_hotels"], [cloudbeds.id])
            self.assertIn("**3**", reply["answer"])
            self.assertIn("**5**", reply["answer"])
            self.assertIn("Cloudbeds PMS", reply["answer"])
            self.assertEqual([call.args[0] for call in execute.call_args_list], ["get_arrivals", "get_departures"])
            self.assertEqual(execute.call_args_list[0].args[1], execute.call_args_list[1].args[1])
            self.assertEqual(save.call_args.args[1], cloudbeds.id)
            self.assertIsNone(save.call_args.args[2].conversation_id)
            load.assert_not_called()
            model.assert_not_called()

    def test_compound_night_question_uses_one_verified_inventory_read(self):
        prop = SimpleNamespace(id="one", provider="mews", timezone=timezone.utc)
        request = main.ChatRequest(
            question="What were the booked occupancy, booked rooms and available rooms on Dec 16, 2026?",
            snapshot_date="2026-12-08",
        )
        with (
            patch("pms.pms_config.authorized_property", return_value=prop),
            patch("pms.snapshots.pms_cache.cache"),
            patch("pms.reporting.pms_queries.PMSQueries.execute", return_value={
                "booked_occupancy_percent": 25, "booked_room_nights": 10, "unbooked_room_nights": 30,
                "data": {"available": True, "fresh": True, "complete": True},
            }) as execute,
            patch("chat.orchestrator.run_chat") as model,
            patch("chat.llm.grounded_answer", return_value="Booked occupancy **25%**. Booked rooms **10**. Unbooked **30**.") as compose,
        ):
            response = main.chat("one", request, {})
        execute.assert_called_once_with("get_occupancy", {"start": "2026-12-16", "end": "2026-12-17"})
        self.assertIn("**25%**", response["answer"])
        self.assertIn("**10**", response["answer"])
        self.assertIn("**30**", response["answer"])
        self.assertEqual(compose.call_args.args[1]["results"]["tool_results"][0]["result"]["booked_room_nights"], 10)
        model.assert_not_called()

    def test_grounding_uses_the_previous_explicit_reporting_date(self):
        prop = SimpleNamespace(id="one", provider="mews", timezone=timezone.utc)
        request = main.ChatRequest(question="How many departures?", snapshot_date="2026-12-08",
                                   history=[{"role": "user", "text": "Show arrivals on Nov 10, 2026."}])
        with (
            patch("pms.pms_config.authorized_property", return_value=prop),
            patch("pms.snapshots.pms_cache.cache"),
            patch("chat.orchestrator.run_chat") as analysis,
            patch("chat.llm.grounded_answer", return_value="**4 reservations**."),
            patch("pms.reporting.pms_queries.PMSQueries.execute", return_value={
                "count": 4, "data": {"available": True, "fresh": True, "complete": True},
            }) as execute,
        ):
            answer = main.chat("one", request, {})["answer"]
        execute.assert_called_once_with("get_departures", {"start": "2026-11-10", "end": "2026-11-11"})
        self.assertIn("**4 reservations**", answer)
        analysis.assert_not_called()

    def test_portfolio_room_type_question_uses_catalog_counts_as_model_evidence(self):
        properties = {
            "one": SimpleNamespace(id="one", name="Garden Hotel", provider="cloudbeds"),
            "two": SimpleNamespace(id="two", name="Harbour Hotel", provider="mews"),
        }
        request = main.ChatRequest(question="how many room types are there in both the hotels ?",
                                   snapshot_date="2026-12-08", additional_hotels=["two"])
        with (
            patch("pms.pms_config.authorized_property", side_effect=lambda hotel, user: properties[hotel]),
            patch("pms.snapshots.pms_cache.cache") as cache,
            patch("chat.llm.grounded_answer", return_value="Model-generated room types summary.") as model,
        ):
            cache.return_value.room_type_count.side_effect = lambda prop: {"one": 2, "two": 3}[prop.id]
            response = main.chat("one", request, {})
            self.assertIn("Model-generated room types summary.", response["answer"])
            self.assertIn("**5 active room types**", model.call_args.args[1]["verified_comparison"])
            self.assertEqual(model.call_count, 3)


    def test_mews_financial_processing_separates_signed_entries_from_net_daily_amounts(self):
        from datetime import date
        from pms.reporting.pms_queries import PMSQueries
        from pms.reporting.pms_query_tools import DateRange
        from chat.chat_financial_answer import financial_answer

        prop = SimpleNamespace(provider="mews", timezone=timezone.utc, room_ids=frozenset())
        queries = PMSQueries(None, prop, dashboard=True)
        rows = [
            {"day": "2025-10-01", "currency": "GBP", "amount": "105.00",
             "accounting_state": "Closed", "category": "SpaceOrder"},
            {"day": "2025-10-01", "currency": "GBP", "amount": "-15.00",
             "accounting_state": "Closed", "category": "ProductOrder"},
            {"day": "2025-10-30", "currency": "GBP", "amount": "-120.00",
             "accounting_state": "Open", "category": "ProductOrder"},
            {"day": "2025-10-30", "currency": "GBP", "amount": "-1000.00",
             "accounting_state": "Closed", "category": "ProductOrder", "canceled": True},
        ]
        with patch.object(queries, "covered", return_value=({"fresh": True, "complete": True}, [rows])):
            result = queries.financial("calculate_revenue", DateRange(start=date(2025, 10, 1), end=date(2025, 11, 1)))
        self.assertEqual(result["totals"], {"GBP": "-30.00"})
        self.assertEqual(result["room_revenue"], {"GBP": "105.00"})
        self.assertEqual(result["by_date"]["2025-10-01"]["GBP"], "90.00")
        self.assertEqual(result["by_date"]["2025-10-02"], {"GBP": "0.00"})
        self.assertEqual(len(result["by_date"]), 31)
        self.assertEqual(result["entry_activity"]["GBP"]["negative_categories"], {"ProductOrder": "-135.00"})
        answer = financial_answer("Revenue", "2025-10-01", "2025-11-01", result)
        summary, details = answer.split("## Report details")
        self.assertIn("October 30 made the period negative", summary)
        self.assertNotIn("Transaction activity", summary)
        self.assertIn("Transaction activity", details)
        self.assertIn("| GBP | 105.00 (1) | -135.00 (2) | **-30.00** |", answer)
        self.assertIn("| ProductOrder | GBP -135.00 |", details)
        self.assertIn("posting reasons are unavailable", details)

        with patch.object(queries, "covered", return_value=({"fresh": False, "complete": False}, [rows])):
            partial = queries.financial("calculate_revenue", DateRange(start=date(2025, 10, 1), end=date(2025, 12, 1)))
        self.assertEqual(set(partial["by_date"]), {"2025-10-01", "2025-10-30"})

        with patch.object(queries, "covered", return_value=({"fresh": True, "complete": True}, [rows])):
            complete = queries.financial("calculate_revenue", DateRange(start=date(2025, 10, 1), end=date(2025, 12, 1)))
        self.assertEqual(len(complete["by_date"]), 61)
        self.assertEqual(complete["by_date"]["2025-11-30"], {"GBP": "0.00"})

    def test_financial_answer_explains_negative_days_before_the_breakdown(self):
        from chat.chat_financial_answer import financial_answer

        result = {
            "totals": {"GBP": "-2048633.45", "EUR": "100"},
            "by_date": {
                "2026-10-01": {"GBP": "1039817.72", "EUR": "100"},
                "2026-10-15": {"GBP": "-61056.91"},
                "2026-10-30": {"GBP": "-2541444.93"},
                "2026-10-31": {"GBP": "-485949.33"},
            },
        }
        answer = financial_answer("Revenue", "2026-10-01", "2026-11-01", result)
        summary, detail = answer.split("## Report details")
        self.assertTrue(summary.startswith("Revenue for October 2026 was **EUR 100, GBP -2,048,633.45**."))
        self.assertNotIn("What drove the total", summary)
        self.assertIn("GBP -3,027,394.26", detail)
        self.assertIn("98.0%", detail)
        self.assertIn("**All other days.** **GBP 978,760.81** combined", detail)
        self.assertIn("**Highest day.** October 1", detail)
        self.assertIn("| 2026-10-31 | GBP -485,949.33 |", detail)
        self.assertNotIn("## Daily breakdown", financial_answer(
            "Revenue", "2026-10-01", "2026-11-01", result, include_daily=False,
        ))

    @patch("chat.orchestrator.run_chat")
    @patch("pms.reporting.pms_queries.PMSQueries.execute")
    @patch("pms.snapshots.pms_cache.cache")
    @patch("pms.pms_config.authorized_property", return_value=SimpleNamespace(provider="mews", timezone=timezone.utc))
    def test_mews_income_and_profit_shows_revenue_and_missing_expenses(self, authorize, cache, execute, model):
        request = main.ChatRequest(
            question="what about the income and loss/profit in march month",
            snapshot_date="2026-12-03",
        )
        execute.side_effect = [
            {"totals": {"USD": "1200.50"}, "basis": "consumed_net_order_items",
             "data": {"fresh": True, "complete": True}},
            {"error": "dates_outside_cached_provider_coverage"},
        ]
        with patch("chat.llm.grounded_answer", return_value="Revenue from consumed order items was USD 1,200.50. Data does not include expenses.") as compose:
            response = main.chat("hotel-001", request, {})
        self.assertEqual(compose.call_args.args[1]["results"]["tool_results"][0]["result"]["totals"], {"USD": "1200.50"})
        self.assertIn("USD 1,200.50", response["answer"])
        self.assertIn("consumed order items", response["answer"])
        self.assertIn("does not include expenses", response["answer"])
        self.assertEqual(response["tool_calls"][0]["endpoints"], ["POST /api/connector/v1/orderItems/getAll"])
        execute.assert_called_once_with("calculate_revenue", {"start": "2026-03-01", "end": "2026-04-01"})
        with patch("chat.llm.grounded_answer", return_value="The cache does not cover the full requested period. Profit or loss is unavailable.") as compose:
            unavailable = main.chat("hotel-001", request, {})
        self.assertEqual(compose.call_args.args[1]["results"]["tool_results"][0]["result"]["error"],
                         "dates_outside_cached_provider_coverage")
        self.assertIn("does not cover the full requested period", unavailable["answer"])
        self.assertIn("Profit or loss is unavailable", unavailable["answer"])
        model.assert_not_called()

    @patch("chat.orchestrator.run_chat")
    @patch("pms.reporting.pms_queries.PMSQueries.execute")
    @patch("pms.snapshots.pms_cache.cache")
    @patch("pms.pms_config.authorized_property")
    def test_monthly_reservations_uses_snapshot_year_and_reports_coverage(self, authorize, cache, execute, model):
        authorize.return_value = SimpleNamespace(provider="cloudbeds", timezone=timezone.utc)
        execute.side_effect = [
            {"count": 12, "data": {"fresh": True, "complete": True}},
            {"count": 12, "data": {"fresh": True, "complete": True}},
            {"error": "dates_outside_cached_provider_coverage"},
        ]
        for question in ("how many reservations in March Month ?", "how many reservations are done in march month?"):
            with self.subTest(question=question):
                request = main.ChatRequest(question=question, snapshot_date="2026-11-24")
                with patch("chat.llm.grounded_answer", return_value="March 2026: **12** reservations.") as compose:
                    answer = main.chat("hotel-001", request, {})["answer"]
                self.assertEqual(compose.call_args.args[1]["results"]["tool_results"][0]["result"]["count"], 12)
                self.assertIn("March 2026: **12**", answer)
                execute.assert_called_with("get_reservations", {"start": "2026-03-01", "end": "2026-04-01"})
        with patch("chat.llm.grounded_answer", return_value="The cache does not cover the full requested period."):
            self.assertIn("does not cover the full requested period", main.chat("hotel-001", request, {})["answer"])
        model.assert_not_called()

    def test_metric_questions_resolve_intent_and_reporting_period(self):
        from chat.chat_daily_metrics import metric_call

        cases = (
            ("Could you tell me the reservation count for March 2025?", "get_reservations", "2025-03-01", "2025-04-01"),
            ("How many reservations were made during March?", "get_booking_activity", "2026-03-01", "2026-04-01"),
            ("Show me arrivals in February 2024", "get_arrivals", "2024-02-01", "2024-03-01"),
            ("Show me arrivals on 11th of Dec. 2026", "get_arrivals", "2026-12-11", "2026-12-12"),
            ("How much revenue from 2026-03-05 through 2026-03-10 with a chart?", "calculate_revenue", "2026-03-05", "2026-03-11"),
        )
        for question, tool, start, end in cases:
            with self.subTest(question=question):
                request = main.ChatRequest(question=question, snapshot_date="2026-11-24")
                actual = metric_call(request, timezone.utc)
                self.assertEqual((actual[0], actual[3]), (tool, {"start": start, "end": end}))

    @patch("chat.orchestrator.run_chat", return_value={"answer": "Which metric and period should I use?"})
    @patch("pms.pms_config.authorized_property", return_value=SimpleNamespace(id="hotel-001", timezone=timezone.utc))
    def test_unresolved_metric_question_requests_clarification(self, authorize, run):
        request = main.ChatRequest(question="compare reservations from that busy stretch", snapshot_date="2026-11-24")
        self.assertIn("Which metric and period", main.chat("hotel-001", request, {})["answer"])

    @patch("chat.orchestrator.run_chat")
    @patch("pms.pms_config.authorized_property")
    def test_reservation_source_uses_selected_provider(self, authorize, model):
        request = main.ChatRequest(
            question="may i know from which data the reservations data was available?",
            snapshot_date="2026-11-24",
        )
        for provider, endpoint in (
            ("cloudbeds", "GET /api/v1.3/getReservations"),
            ("mews", "POST /api/connector/v1/reservations/getAll/2023-06-06"),
        ):
            with self.subTest(provider=provider):
                authorize.return_value = SimpleNamespace(provider=provider)
                with patch("chat.llm.grounded_answer", return_value=f"Source: {endpoint}.") as compose:
                    self.assertIn(endpoint, main.chat("hotel-001", request, {})["answer"])
                self.assertEqual(compose.call_args.args[1]["results"]["endpoint"], endpoint)
        model.assert_not_called()

    def test_blank_question(self):
        with self.assertRaises(ValidationError):
            main.ChatRequest(question=" ",snapshot_date="2026-10-21")

    @patch("chat.orchestrator.run_chat")
    @patch("pms.snapshots.pms_cache.cache")
    @patch("pms.pms_config.authorized_property")
    def test_chat_uses_a_validated_property_and_live_tools(self, authorize, cache, run):
        from types import SimpleNamespace
        from datetime import timezone

        authorize.return_value = SimpleNamespace(id="hotel-001", timezone=timezone.utc)
        run.return_value = {"answer": "Ready"}
        user = {"email": "operator@example.com"}
        request = main.ChatRequest(question="Review", snapshot_date="2026-10-21")
        self.assertEqual(main.chat("hotel-001", request, user), {"answer": "Ready", "data_status": {}, "tool_calls": []})
        authorize.assert_called_once_with("hotel-001", user)
        self.assertTrue(callable(run.call_args.kwargs["tool_executor"]))
        self.assertIn("get_occupancy", [tool["function"]["name"] for tool in run.call_args.kwargs["definitions"]])

    @patch("routes.chat.chat")
    def test_alias(self, chat):
        request = main.ChatRequest(question="Review", snapshot_date="2026-10-21")
        user = {"email": "operator@example.com"}
        main.rag_chat("hotel-001", request, user)
        chat.assert_called_once_with("hotel-001", request, user)

    def test_only_unified_chat_in_docs(self):
        self.assertNotIn("/hotels/{hotel_id}/chat/rag",main.app.openapi()["paths"])

    @patch.dict("os.environ",{"LLM_API_KEY":""})
    def test_missing_key(self):
        with self.assertRaises(HTTPException):
            llm.complete([])

    @patch.dict("os.environ",{"LLM_API_KEY":"test"})
    @patch("chat.llm.urlopen")
    def test_provider_response(self,urlopen):
        urlopen.return_value.__enter__.return_value=io.BytesIO(
            b'{"choices":[{"message":{"role":"assistant","content":"Answer"},"finish_reason":"stop"}]}')
        self.assertEqual(llm.complete([])[0],"Answer")
