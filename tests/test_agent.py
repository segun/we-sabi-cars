import json
import logging
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import httpx2
from agents import Model, ModelResponse, Usage
from agents.models.openai_responses import OpenAIResponsesModel
from openai import AsyncOpenAI
from openai.types.responses.response_function_web_search import (
    ActionOpenPage, ActionSearch, ActionSearchSource, ResponseFunctionWebSearch,
)
from openai.types.responses.response_output_message import ResponseOutputMessage
from openai.types.responses.response_output_text import ResponseOutputText

from car_finder.agent import (CarFinderAgent, Listing, ListingLocation, ListingLocations, ScheduleInterpretation, SearchAnswer,
                              listing_photos, render_answer)
from car_finder.accounts import Accounts
from car_finder.app_logging import TRACE, LogStore, SharedLogHandler, reset_log_context, set_log_context
from car_finder.analytics import Analytics
from car_finder.config import AgentModels
from car_finder.database import Database
from car_finder.markets import SearchMarket
from car_finder.search_flow import SearchInterpretation
from car_finder.sessions import replayable


URL = "https://jiji.ng/lekki/cars/gle-450-2021-example.html"
URLS = [URL] + [URL.replace("-example.html", f"-example-{number}.html") for number in range(2, 6)]


def listing(url=URL):
    return Listing(
        title="2021 Mercedes-Benz GLE 450", url=url, price="₦70,000,000", mileage="61,000 km",
        location="Lagos, Nigeria", condition="Foreign used", transmission="Automatic",
        details=[], missing_details=[],
    )


class FakeModel(Model):
    def __init__(self):
        self.inputs = []
        self.settings = []

    async def get_response(self, system_instructions, input, model_settings, tools, output_schema,
                           handoffs, tracing, **kwargs):
        self.inputs.append(input)
        self.settings.append((model_settings, tools))
        answer = SearchAnswer(kind="results", message="Found five", listings=[listing(url) for url in URLS])
        search = ResponseFunctionWebSearch(
            id="search_1", type="web_search_call", status="completed",
            action=ActionSearch(type="search", sources=[ActionSearchSource(type="url", url=url) for url in URLS]),
        )
        message = ResponseOutputMessage(
            id="msg_1", type="message", role="assistant", status="completed",
            content=[ResponseOutputText(type="output_text", text=answer.model_dump_json(), annotations=[])],
        )
        return ModelResponse(output=[search, message], usage=Usage(), response_id="resp_test")

    async def stream_response(self, *args, **kwargs):
        if False:
            yield None


class StaticModel(Model):
    def __init__(self, answer, sources=(), open_pages=()):
        self.answer = answer
        self.sources = sources
        self.open_pages = open_pages

    async def get_response(self, system_instructions, input, model_settings, tools, output_schema,
                           handoffs, tracing, **kwargs):
        output = []
        if self.sources:
            output.append(ResponseFunctionWebSearch(
                id="search_static", type="web_search_call", status="completed",
                action=ActionSearch(type="search", sources=[ActionSearchSource(type="url", url=url)
                                                            for url in self.sources]),
            ))
        for index, url in enumerate(self.open_pages):
            output.append(ResponseFunctionWebSearch(
                id=f"open_static_{index}", type="web_search_call", status="completed",
                action=ActionOpenPage(type="open_page", url=url),
            ))
        output.append(ResponseOutputMessage(
            id="msg_static", type="message", role="assistant", status="completed",
            content=[ResponseOutputText(type="output_text", text=self.answer.model_dump_json(), annotations=[])],
        ))
        return ModelResponse(output=output, usage=Usage(), response_id="resp_static")

    async def stream_response(self, *args, **kwargs):
        if False:
            yield None


def configure_market_models(finder):
    market = SearchMarket(
        scope="market", user_location="Lagos", country_code="NG", region=None, city="Lagos",
        restricted_sites=[],
    )
    finder.criteria_agent.model = StaticModel(SearchInterpretation(
        intent="refine_search", make="Mercedes-Benz", model="GLE 450", market=market,
        location_in_latest_message=False, site_action="unspecified", sites=[],
    ))
    for user in (1, 10, 20):
        finder.preferences.add_location(user, market)
        finder.preferences.set_default_location(user, finder.preferences.locations(user)[0]["location_key"])
        finder.preferences.add_sites(user, ["jiji.ng"])
        finder.preferences.set_default_sites(user, True)
    finder.location_agent.model = StaticModel(ListingLocations(locations=[
        ListingLocation(url=url, location="Lagos, Nigeria") for url in URLS
    ]), URLS, URLS)


class AgentTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_search_routes_and_prices_each_agent_independently(self):
        class MeasuredModel(Model):
            def __init__(self, model, delegate):
                self.model, self.delegate = model, delegate

            async def get_response(self, *args, **kwargs):
                response = await self.delegate.get_response(*args, **kwargs)
                response.usage = Usage(input_tokens=1000, output_tokens=100)
                return response

            async def stream_response(self, *args, **kwargs):
                if False:
                    yield None

        with TemporaryDirectory() as directory:
            database = Database(Path(directory) / "usage.db")
            Accounts(database)
            finder = CarFinderAgent(database.target, "legacy", database=database, models=AgentModels())
            configure_market_models(finder)
            finder.criteria_agent.model = MeasuredModel("gpt-6-luna", finder.criteria_agent.model)
            finder.agent.model = MeasuredModel("gpt-6.2-sol", FakeModel())
            finder.location_agent.model = MeasuredModel("gpt-6.2-sol", finder.location_agent.model)
            reply = await finder.run(10, 10, "Find a GLE 450 in Lagos")

            self.assertEqual(reply.outcome, "results")
            self.assertEqual((reply.usage.input_tokens, reply.usage.output_tokens, reply.usage.web_search_calls),
                             (3000, 300, 2))
            self.assertEqual(reply.usage.estimated_usd, Decimal("0.02615"))
            self.assertEqual({(part.agent, part.model, part.calls) for part in reply.usage.components}, {
                ("Car Finder search interpreter", "gpt-6-luna", 1),
                ("Car Finder", "gpt-6.2-sol", 1),
                ("Car Finder listing location verifier", "gpt-6.2-sol", 1),
            })
            analytics = Analytics(database)
            analytics.record(10, "request", "legacy", "results", reply.usage)
            self.assertEqual(analytics.report()["runs"], 1)
            self.assertEqual(analytics.report()["result_sets"], 1)
            self.assertEqual(analytics.report()["estimated_usd"], Decimal("0.02615"))
            breakdown = analytics.agent_breakdown()
            self.assertEqual(len(breakdown), 3)
            self.assertEqual(sum(row["input_tokens"] for row in breakdown), 3000)
            with database.transaction() as q:
                self.assertEqual(q.execute("SELECT model FROM usage_events").fetchone()["model"], "mixed")

    async def test_trace_records_search_steps_candidates_and_verification(self):
        with TemporaryDirectory() as directory:
            database = Database(Path(directory) / "trace.db")
            store = LogStore(database)
            store.set_level("TRACE")
            handler = SharedLogHandler(store, "bot", poll_seconds=.05)
            logger = logging.getLogger("car_finder.agent")
            previous_level, previous_propagate = logger.level, logger.propagate
            logger.setLevel(TRACE)
            logger.propagate = False
            logger.addHandler(handler)
            context = set_log_context(request_id="telegram:99", user_id=10)
            try:
                finder = CarFinderAgent(database.target, "unused")
                finder.agent.model = FakeModel()
                configure_market_models(finder)
                result = await finder.run(10, 10, "Find a GLE 450 in Lagos")
                self.assertEqual(result.result_count, 5)
                handler.queue.join()
                logs = store.search(request_id="telegram:99")["logs"]
                messages = [row["message"] for row in logs]
                self.assertIn("Search criteria interpreted", messages)
                self.assertIn("Web search action completed", messages)
                self.assertIn("Marketplace search result", messages)
                self.assertIn("Listing location verification results", messages)
                self.assertIn("Search verification completed", messages)
                listing_event = next(row for row in logs if row["message"] == "Marketplace search result")
                self.assertEqual(len(listing_event["details"]["listings"]), 5)
                self.assertEqual(listing_event["user_id"], 10)
            finally:
                reset_log_context(context)
                logger.removeHandler(handler)
                logger.setLevel(previous_level)
                logger.propagate = previous_propagate
                handler.close()

    async def test_sdk_agent_uses_web_search_and_remembers_each_chat(self):
        with TemporaryDirectory() as directory:
            finder = CarFinderAgent(str(Path(directory) / "agent.db"), "unused")
            model = FakeModel()
            finder.agent.model = model
            configure_market_models(finder)

            first = await finder.reply(10, 10, "Find a GLE 450 in Lagos")
            second = await finder.reply(10, 10, "Only below 90 million")
            await finder.reply(20, 20, "Find a Camry")
            await finder.reset(10, 10)
            await finder.reply(10, 10, "Start over")

        self.assertIn(URL, first)
        self.assertIn("listing details need verification", second)
        self.assertGreater(len(model.inputs[1]), len(model.inputs[0]))
        self.assertEqual(len(model.inputs[2]), len(model.inputs[0]))
        self.assertEqual(len(model.inputs[3]), len(model.inputs[0]))
        settings, tools = model.settings[0]
        self.assertIn("web_search_call.action.sources", settings.response_include)
        self.assertTrue(any(type(tool).__name__ == "WebSearchTool" for tool in tools))

    async def test_agents_sdk_encodes_a_web_search_and_parses_the_response(self):
        requests = []
        answer = SearchAnswer(kind="results", message="Found five", listings=[listing(url) for url in URLS])

        def handle(request):
            requests.append(json.loads(request.content))
            return httpx2.Response(200, json={
                "id": "resp_test", "object": "response", "created_at": 1,
                "model": "gpt-6.2-astra", "parallel_tool_calls": True,
                "tool_choice": "auto", "tools": [], "output": [
                    {"type": "web_search_call", "id": "ws_test", "status": "completed",
                     "action": {"type": "search", "sources": [{"type": "url", "url": url} for url in URLS]}},
                    {"type": "message", "id": "msg_test", "role": "assistant", "status": "completed",
                     "content": [{"type": "output_text", "text": answer.model_dump_json(), "annotations": []}]},
                ],
                "usage": {"input_tokens": 10, "output_tokens": 10, "total_tokens": 20,
                          "input_tokens_details": {"cached_tokens": 0},
                          "output_tokens_details": {"reasoning_tokens": 0}},
            })

        with TemporaryDirectory() as directory:
            async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as transport:
                client = AsyncOpenAI(api_key="test", http_client=transport, max_retries=0)
                finder = CarFinderAgent(str(Path(directory) / "agent.db"), "gpt-6.2-astra")
                finder.agent.model = OpenAIResponsesModel("gpt-6.2-astra", client)
                configure_market_models(finder)
                result = await finder.run(1, 1, "Find a GLE 450 in Lagos")

        self.assertIn(URL, result.text)
        self.assertEqual((result.usage.input_tokens, result.usage.output_tokens, result.usage.web_search_calls),
                         (10, 10, 2))
        self.assertIn("web_search_call.action.sources", requests[0]["include"])
        self.assertEqual(requests[0]["tools"][0]["type"], "web_search")
        self.assertEqual(requests[0]["tools"][0]["user_location"],
                         {"type": "approximate", "country": "NG", "city": "Lagos"})

    async def test_schedule_agent_receives_search_history_without_web_tools(self):
        requests = []
        interpreted = ScheduleInterpretation(
            action="create", message="", frequency="daily", local_time="07:00",
            timezone_name=None, criteria="2021 GLE 450 in Lagos under ₦90m",
        )

        def handle(request):
            requests.append(json.loads(request.content))
            return httpx2.Response(200, json={
                "id": "resp_schedule", "object": "response", "created_at": 1,
                "model": "gpt-6.2-astra", "parallel_tool_calls": True,
                "tool_choice": "auto", "tools": [], "output": [
                    {"type": "message", "id": "msg_schedule", "role": "assistant", "status": "completed",
                     "content": [{"type": "output_text", "text": interpreted.model_dump_json(), "annotations": []}]},
                ],
                "usage": {"input_tokens": 100, "output_tokens": 30, "total_tokens": 130,
                          "input_tokens_details": {"cached_tokens": 0},
                          "output_tokens_details": {"reasoning_tokens": 0}},
            })

        with TemporaryDirectory() as directory:
            async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as transport:
                client = AsyncOpenAI(api_key="test", http_client=transport, max_retries=0)
                finder = CarFinderAgent(str(Path(directory) / "agent.db"), "gpt-6.2-astra")
                finder.agent.model = FakeModel()
                configure_market_models(finder)
                finder.schedule_agent.model = OpenAIResponsesModel("gpt-6.2-astra", client)
                await finder.run(1, 1, "Find a 2021 GLE 450 in Lagos under ₦90m")
                await finder.record_schedule_clarification(1, 1, "Is that time AM or PM?")
                result = await finder.interpret_schedule(1, 1, "Send me this search every day at 7am")

        self.assertEqual(result.interpretation.local_time, "07:00")
        self.assertEqual(result.usage.web_search_calls, 0)
        self.assertEqual(result.usage.input_tokens, 100)
        self.assertEqual(requests[0].get("tools", []), [])
        self.assertIn("Find a 2021 GLE 450", json.dumps(requests[0]["input"], ensure_ascii=False))
        self.assertIn("Is that time AM or PM?", json.dumps(requests[0]["input"], ensure_ascii=False))

    def test_only_sourced_links_are_shown_and_duplicates_are_removed(self):
        answer = SearchAnswer(kind="results", message="Found them", listings=[
            listing(), listing(URL + "?utm_source=example"), listing("https://other.example/fake"),
            listing("https://jiji.ng@evil.example/fake"),
        ])
        response = {"output": [{"type": "web_search_call", "action": {
            "type": "search", "sources": [{"url": URL}],
        }}]}
        text = render_answer(answer, [response])
        self.assertEqual(text.count("1. 2021 Mercedes-Benz GLE 450"), 1)
        self.assertNotIn("other.example", text)
        self.assertNotIn("evil.example", text)
        self.assertIn("listing details need verification", text)

    def test_no_source_is_not_presented_as_a_listing(self):
        answer = SearchAnswer(kind="results", message="Found it", listings=[listing()])
        self.assertIn("couldn't verify", render_answer(answer, []))

    def test_no_results_requires_a_web_search(self):
        answer = SearchAnswer(kind="no_results", message="None", listings=[])
        self.assertIn("couldn't complete a web search", render_answer(answer, []))
        search = {"output": [{"type": "web_search_call", "status": "completed"}]}
        self.assertIn("couldn't find sourced listings", render_answer(answer, [search]))

    def test_cited_source_does_not_receive_missing_citation_notice(self):
        answer = SearchAnswer(kind="results", message="Found it", listings=[listing()])
        response = {"output": [{"type": "message", "content": [{"annotations": [
            {"type": "url_citation", "url": URL},
        ]}]}]}
        text = render_answer(answer, [response])
        self.assertIn(URL, text)
        self.assertNotIn("Source was consulted", text)

    def test_photo_must_come_from_the_same_sourced_listing(self):
        answer = SearchAnswer(kind="results", message="Found it", listings=[listing()])
        response = {"output": [{"type": "web_search_call", "action": {
            "type": "search", "sources": [{"url": URL}],
        }, "results": [
            {"type": "image_result", "source_website_url": "https://other.example/car", "image_url": "https://cdn.example/wrong.jpg"},
            {"type": "image_result", "source_website_url": URL, "image_url": "http://127.0.0.1/private"},
            {"type": "image_result", "source_website_url": URL, "image_url": "https://cdn.example/right.jpg"},
        ]}]}
        photos = listing_photos(answer, [response])
        self.assertEqual(len(photos), 1)
        self.assertEqual(photos[0]["url"], "https://cdn.example/right.jpg")

    def test_image_results_are_not_replayed_as_unsupported_input(self):
        item = {"type": "web_search_call", "id": "one", "results": [{"type": "image_result"}]}
        result = replayable([item])
        self.assertNotIn("results", result[0])
        self.assertIn("results", item)
