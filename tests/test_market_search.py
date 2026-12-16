import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from agents import Model, ModelResponse, Usage
from openai.types.responses.response_function_web_search import (
    ActionOpenPage, ActionSearch, ActionSearchSource, ResponseFunctionWebSearch,
)
from openai.types.responses.response_output_message import ResponseOutputMessage
from openai.types.responses.response_output_text import ResponseOutputText

from car_finder.agent import CarFinderAgent, Listing, SearchAnswer
from car_finder.accounts import Accounts
from car_finder.analytics import Analytics
from car_finder.database import Database
from car_finder.markets import SearchMarket, valid_market
from car_finder.search_flow import SearchInterpretation
from car_finder.service import ConversationService
from car_finder.topics import is_car_related


def candidate(url, location="Toronto, ON"):
    return Listing(title="2022 Toyota RAV4", url=url, price="CAD 25,000", mileage="30,000 km",
                   location=location, condition="Used", transmission="Automatic", details=[], missing_details=[])


class ScriptedModel(Model):
    def __init__(self, steps):
        self.steps = list(steps)
        self.inputs = []
        self.instructions = []
        self.tool_snapshots = []

    async def get_response(self, system_instructions, input, model_settings, tools, output_schema,
                           handoffs, tracing, **kwargs):
        self.inputs.append(input)
        self.instructions.append(system_instructions)
        self.tool_snapshots.append(tools)
        if not self.steps:
            raise AssertionError("Unexpected model call")
        answer, sources, opened = self.steps.pop(0)
        output = []
        if sources:
            output.append(ResponseFunctionWebSearch(
                id="search", type="web_search_call", status="completed",
                action=ActionSearch(type="search", sources=[ActionSearchSource(type="url", url=url)
                                                            for url in sources]),
            ))
        for index, url in enumerate(opened):
            output.append(ResponseFunctionWebSearch(
                id=f"open_{index}", type="web_search_call", status="completed",
                action=ActionOpenPage(type="open_page", url=url),
            ))
        output.append(ResponseOutputMessage(
            id="message", type="message", role="assistant", status="completed",
            content=[ResponseOutputText(type="output_text", text=answer.model_dump_json(), annotations=[])],
        ))
        return ModelResponse(output=output, usage=Usage(input_tokens=10, output_tokens=6), response_id="response")

    async def stream_response(self, *args, **kwargs):
        if False:
            yield None


def market(location="Canada", *, country="CA", city=None, region=None, restricted=()):
    return SearchMarket(scope="market", user_location=location, country_code=country,
                        city=city, region=region, restricted_sites=list(restricted))


def criteria(place, *, intent="new_search", latest=True):
    return SearchInterpretation(intent=intent, make="Toyota", model="RAV4", market=place,
                                location_in_latest_message=latest, site_action="unspecified", sites=[])


def configure_preferences(finder, user_id, place, sites):
    finder.preferences.add_location(user_id, place)
    finder.preferences.set_default_location(user_id, finder.preferences.locations(user_id)[0]["location_key"])
    finder.preferences.add_sites(user_id, sites)
    finder.preferences.set_default_sites(user_id, True)


class MarketMatchingTests(unittest.TestCase):
    def test_market_accepts_interpreted_places_without_a_local_geography_list(self):
        for label, country in (("Sandton", "ZA"), ("Ikeja", "NG"), ("Fukuoka", "JP")):
            with self.subTest(label=label):
                self.assertTrue(valid_market(market(label, country=country, city=label), [label]))
        self.assertFalse(valid_market(market("Canada", country="ZZ"), ["Canada"]))
        self.assertFalse(valid_market(market("Lagos, Nigeria", country="CA"), ["Lagos, Nigeria"]))
        self.assertTrue(valid_market(market("Georgia", country="US", region="Georgia"), ["Georgia"]))
        toronto = market("Toronto, Canada", city="Toronto")
        self.assertTrue(valid_market(toronto, ["Honda Accord Toronto, Canada"]))
        self.assertTrue(valid_market(toronto, ["a Honda Accord in Toronto, Canada"]))

    def test_selected_market_must_come_from_the_customers_messages(self):
        self.assertTrue(valid_market(market(), ["Find a car", "Canada"]))
        self.assertFalse(valid_market(market(), ["Find a car in Nigeria"]))
        self.assertFalse(valid_market(market("Canada", country="NG"), ["Canada"]))
        self.assertFalse(valid_market(market("Nigeria", country="NG"), ["Find a car in Nigeria", "Canada"]))
        self.assertFalse(valid_market(market(), ["Find a car", "Toronto, Canada"]))
        self.assertTrue(valid_market(market("Toronto, Canada", city="Toronto"), ["Find a car", "Toronto, Canada"]))
        self.assertTrue(valid_market(market(), ["Find a car in Canada", "I live in Lagos"]))

    def test_location_changes_are_not_rejected_after_results(self):
        for reply in ("Canada", "Toronto, Canada", "in Toronto", "Paris, France", "near Sandton",
                      "Bengaluru, India", "Fukuoka, Japan"):
            with self.subTest(reply=reply):
                self.assertTrue(is_car_related(reply, has_car_context=True, awaiting_clarification=False))
                self.assertFalse(is_car_related(reply, has_car_context=False, awaiting_clarification=False))
        self.assertFalse(is_car_related("Tell me a joke, please", has_car_context=True))


class MarketSearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_filters_mismatches_and_keeps_ranked_sources(self):
        first_urls = [f"https://www.autotrader.ca/a/toyota/{number}" for number in range(5)]
        alternate = "https://www.cargurus.ca/Cars/inventorylisting/123"
        wrong_market = "https://jiji.ng/lagos/cars/incorrect"
        first = SearchAnswer(kind="results", message="", listings=[
            candidate(url).model_copy(update={"location_match": "mismatch" if i == 1 else "match"})
            for i, url in enumerate(first_urls)
        ] + [candidate(alternate), candidate(wrong_market, "Lagos, Nigeria")])
        with TemporaryDirectory() as directory:
            finder = CarFinderAgent(str(Path(directory) / "test.db"), "gpt-6.2-astra")
            finder.agent.model = search_model = ScriptedModel([
                (first, first_urls + [alternate, wrong_market], []),
            ])
            finder.criteria_agent.model = market_model = ScriptedModel([(criteria(market()), [], [])])
            configure_preferences(finder, 1, market(), ["autotrader.ca", "cargurus.ca"])
            result = await finder.run(1, 1, "I live in Lagos. Find a 2022 Toyota RAV4 in Canada.")
            session = finder._session(1, 1)
            history = await session.get_items()
            session.close()

        self.assertEqual(result.outcome, "results")
        self.assertEqual(result.result_count, 5)
        self.assertIn(first_urls[0], result.text)
        self.assertIn(alternate, result.text)
        self.assertNotIn(first_urls[1], result.text)
        self.assertNotIn(wrong_market, result.text)
        self.assertLess(result.text.index(first_urls[2]), result.text.index(alternate))
        self.assertEqual(len(search_model.inputs), 1)
        self.assertIn("Canada", json.dumps(market_model.inputs[0]))
        self.assertEqual((result.usage.input_tokens, result.usage.output_tokens, result.usage.web_search_calls),
                         (20, 12, 1))
        self.assertTrue(any(alternate in str(item.get("content")) for item in history if item.get("role") == "assistant"))
        self.assertFalse(any("Internal search continuation" in str(item) for item in history))

    async def test_search_filters_mismatches_from_the_initial_candidate_pool(self):
        first_urls = [f"https://autotrader.ca/car/{number}" for number in range(3)] + [
            f"https://cargurus.ca/car/{number}" for number in range(3, 5)]
        later_urls = [f"https://autotrader.ca/car/{number}" for number in range(5, 8)]
        first = SearchAnswer(kind="results", message="", listings=[
            candidate(url, None if index == 0 else "Toronto, ON").model_copy(update={
                "location_match": "mismatch" if index in (3, 4) else "match"})
            for index, url in enumerate(first_urls + later_urls)
        ])
        with TemporaryDirectory() as directory:
            finder = CarFinderAgent(str(Path(directory) / "test.db"), "gpt-6.2-astra")
            finder.criteria_agent.model = ScriptedModel([(criteria(market()), [], [])])
            configure_preferences(finder, 1, market(), ["autotrader.ca", "cargurus.ca"])
            finder.agent.model = search = ScriptedModel([(first, first_urls + later_urls, [])])
            result = await finder.run(1, 1, "Find a Toyota RAV4 in Canada")

        self.assertEqual((result.outcome, result.result_count), ("results", 5))
        for url in first_urls[:3] + later_urls[:2]:
            self.assertIn(url, result.text)
        for url in first_urls[3:] + later_urls[2:]:
            self.assertNotIn(url, result.text)
        self.assertEqual(len(search.inputs), 1)
        self.assertEqual((result.usage.input_tokens, result.usage.output_tokens, result.usage.web_search_calls),
                         (20, 12, 1))

    async def test_partial_search_delivers_matches_and_counts_one_search(self):
        urls = [f"https://autotrader.ca/car/{number}" for number in range(4)]
        answer = SearchAnswer(kind="results", message="", listings=[candidate(url) for url in urls])
        none = SearchAnswer(kind="no_results", message="", listings=[])
        with TemporaryDirectory() as directory:
            path = Path(directory) / "test.db"
            database = Database(path)
            accounts, analytics = Accounts(database), Analytics(database)
            accounts.get_or_create(42, 42)
            accounts.save_name(42, "Olu")
            accounts.save_email(42, "customer@example.com")
            finder = CarFinderAgent(str(path), "gpt-6.2-astra", database=database)
            finder.criteria_agent.model = ScriptedModel([(criteria(market()), [], [])])
            configure_preferences(finder, 42, market(), ["autotrader.ca"])
            finder.agent.model = search = ScriptedModel([
                (answer, urls, []), (none, urls, []), (none, urls, []),
            ])
            service = ConversationService(finder, accounts=accounts, analytics=analytics)
            _, delivery = await service.respond({"update_id": 1, "message": {
                "chat": {"id": 42, "type": "private"}, "from": {"id": 42},
                "text": "Find a Toyota RAV4 in Canada",
            }})
            service.finish_delivery(delivery, delivered=True)

            self.assertIn("Found: 4 listings", delivery.text)
            self.assertTrue(all(url in delivery.text for url in urls))
            self.assertEqual(accounts.used_today(42), 1)
            self.assertFalse(accounts.reserve_result(42, "another-search"))
            self.assertEqual(len(search.inputs), 1)
            report = analytics.report()
            self.assertEqual((report["result_sets"], report["input_tokens"], report["web_search_calls"]), (1, 20, 1))

    async def test_search_model_cannot_return_a_partial_listing_as_a_message(self):
        url = "https://autotrader.ca/car/1"
        answer = SearchAnswer(kind="message", message=f"I found one listing: {url}", listings=[])
        with TemporaryDirectory() as directory:
            finder = CarFinderAgent(str(Path(directory) / "test.db"), "gpt-6.2-astra")
            finder.criteria_agent.model = ScriptedModel([(criteria(market()), [], [])])
            configure_preferences(finder, 1, market(), ["autotrader.ca"])
            finder.agent.model = ScriptedModel([
                (answer, [url], []), (SearchAnswer(kind="no_results", message="", listings=[]), [], []),
            ])
            result = await finder.run(1, 1, "Find a Toyota RAV4 in Canada")
        self.assertEqual((result.outcome, result.result_count), ("no_results", 0))
        self.assertNotIn(url, result.text)
        self.assertIn("allowance hasn't been used", result.text)

    async def test_unstructured_search_response_fails_without_a_second_request(self):
        url = "https://autotrader.ca/car/123"
        message = SearchAnswer(kind="message", message=f"I found a car: {url}", listings=[])
        structured = SearchAnswer(kind="results", message="", listings=[candidate(url)])
        none = SearchAnswer(kind="no_results", message="", listings=[])
        with TemporaryDirectory() as directory:
            finder = CarFinderAgent(str(Path(directory) / "test.db"), "gpt-6.2-astra")
            finder.criteria_agent.model = ScriptedModel([(criteria(market()), [], [])])
            configure_preferences(finder, 1, market(), ["autotrader.ca"])
            finder.agent.model = search = ScriptedModel([
                (message, [url], []), (structured, [url], []), (none, [], []),
            ])
            result = await finder.run(1, 1, "Find a Toyota RAV4 in Canada")
        self.assertEqual((result.outcome, result.result_count), ("no_results", 0))
        self.assertNotIn(url, result.text)
        self.assertEqual(len(search.inputs), 1)

    async def test_search_source_can_supply_listing_without_a_separate_verifier(self):
        url = "https://www.autotrader.ca/a/toyota/123"
        answer = SearchAnswer(kind="results", message="", listings=[candidate(url)])
        with TemporaryDirectory() as directory:
            finder = CarFinderAgent(str(Path(directory) / "test.db"), "gpt-6.2-astra")
            finder.agent.model = ScriptedModel([(answer, [url], []),
                                               (SearchAnswer(kind="no_results", message="", listings=[]), [url], []),
                                               (SearchAnswer(kind="no_results", message="", listings=[]), [url], [])])
            finder.criteria_agent.model = ScriptedModel([(criteria(market()), [], [])])
            configure_preferences(finder, 1, market(), ["autotrader.ca", "cargurus.ca"])
            result = await finder.run(1, 1, "Find a Toyota RAV4 in Canada")
        self.assertEqual((result.outcome, result.result_count), ("results", 1))
        self.assertIn(url, result.text)

    async def test_single_listing_does_not_trigger_an_additional_search(self):
        url = "https://www.autotrader.ca/a/toyota/123"
        answer = SearchAnswer(kind="results", message="", listings=[candidate(url)])
        with TemporaryDirectory() as directory:
            finder = CarFinderAgent(str(Path(directory) / "test.db"), "gpt-6.2-astra")
            finder.agent.model = search = ScriptedModel([(answer, [url], [])])
            finder.criteria_agent.model = ScriptedModel([(criteria(market()), [], [])])
            configure_preferences(finder, 1, market(), ["autotrader.ca", "cargurus.ca"])
            result = await finder.run(1, 1, "Find a Toyota RAV4 in Canada")
        self.assertEqual((result.outcome, result.result_count), ("results", 1))
        self.assertIn("Found: 1 listing", result.text)
        self.assertIn(url, result.text)
        self.assertEqual(len(search.inputs), 1)

    async def test_explicit_single_site_is_respected_and_reported(self):
        allowed = [f"https://jiji.ng/lagos/cars/{number}" for number in range(5)]
        other = "https://www.cars45.com/listing/456"
        answer = SearchAnswer(kind="results", message="", listings=[
            candidate(url, "Lagos, Nigeria") for url in [*allowed, other]
        ])
        with TemporaryDirectory() as directory:
            finder = CarFinderAgent(str(Path(directory) / "test.db"), "gpt-6.2-astra")
            finder.agent.model = search = ScriptedModel([(answer, [*allowed, other], [])])
            finder.criteria_agent.model = ScriptedModel([
                (criteria(market("Lagos, Nigeria", country="NG", city="Lagos")), [], []),
            ])
            configure_preferences(finder, 1, market("Lagos, Nigeria", country="NG", city="Lagos"), ["jiji.ng"])
            result = await finder.run(1, 1, "Find a Toyota RAV4 in Lagos, Nigeria only on jiji.ng")
        self.assertEqual(len(search.inputs), 1)
        self.assertEqual((result.outcome, result.result_count), ("results", 5))
        self.assertTrue(all(url in result.text for url in allowed))
        self.assertIn("jiji.ng", json.dumps(search.inputs[0]))
        self.assertNotIn(other, result.text)
        self.assertIn("all from jiji.ng", result.text)

    async def test_clarification_asks_for_the_search_market(self):
        with TemporaryDirectory() as directory:
            finder = CarFinderAgent(str(Path(directory) / "test.db"), "gpt-6.2-astra")
            finder.criteria_agent.model = ScriptedModel([(criteria(None, latest=False), [], [])])
            finder.agent.model = ScriptedModel([])
            result = await finder.run(1, 1, "Find a Toyota RAV4")
            session = finder._session(1, 1)
            history = await session.get_items()
            session.close()
        self.assertEqual(result.outcome, "clarification")
        self.assertIn("Where should I search for the car?", result.text)
        self.assertTrue(any(result.text == item.get("content") for item in history if item.get("role") == "assistant"))

    async def test_telegram_location_change_and_usage_accounting(self):
        def update(number, text):
            return {"update_id": number, "message": {
                "chat": {"id": 42, "type": "private"}, "from": {"id": 42}, "text": text,
            }}

        nigeria_urls = [f"https://jiji.ng/lagos/cars/{i}" for i in range(3)] + [
            f"https://cars45.com/listing/{i}" for i in range(3, 5)]
        canada_urls = [f"https://autotrader.ca/car/{i}" for i in range(3)] + [
            f"https://cargurus.ca/car/{i}" for i in range(3, 5)]
        nigeria_answer = SearchAnswer(kind="results", message="", listings=[
            candidate(url, "Lagos, Nigeria") for url in nigeria_urls
        ])
        canada_answer = SearchAnswer(kind="results", message="", listings=[candidate(url) for url in canada_urls])
        with TemporaryDirectory() as directory:
            path = Path(directory) / "test.db"
            database = Database(path)
            accounts, analytics = Accounts(database), Analytics(database)
            accounts.get_or_create(42, 42)
            accounts.save_name(42, None)
            accounts.save_email(42, "customer@example.com")
            accounts.set_plan(42, "tier1_weekly", datetime.now(timezone.utc) + timedelta(days=1))
            finder = CarFinderAgent(str(path), "gpt-6.2-astra", database=database)
            finder.agent.model = ScriptedModel([(nigeria_answer, nigeria_urls, []),
                                                (canada_answer, canada_urls, [])])
            finder.criteria_agent.model = ScriptedModel([
                (criteria(market("Lagos, Nigeria", country="NG", city="Lagos")), [], []),
                (criteria(market("Toronto, Canada", city="Toronto"), intent="refine_search"), [], []),
            ])
            configure_preferences(finder, 42, market("Lagos, Nigeria", country="NG", city="Lagos"),
                                  ["jiji.ng", "cars45.com", "autotrader.ca", "cargurus.ca"])
            service = ConversationService(finder, accounts=accounts, analytics=analytics)
            _, first = await service.respond(update(1, "Find a Toyota RAV4 in Lagos, Nigeria"))
            service.finish_delivery(first, delivered=True)
            _, second = await service.respond(update(2, "Toronto, Canada"))
            service.finish_delivery(second, delivered=True)
            report = analytics.report()

        self.assertIn(nigeria_urls[0], first.text)
        self.assertIn(canada_urls[0], second.text)
        self.assertNotIn(nigeria_urls[0], second.text)
        self.assertEqual((report["input_tokens"], report["output_tokens"], report["web_search_calls"]), (40, 24, 2))

    async def test_scheduled_search_uses_the_same_checks_in_its_own_session(self):
        urls = [f"https://autotrader.ca/car/{i}" for i in range(3)] + [
            f"https://cargurus.ca/car/{i}" for i in range(3, 5)]
        answer = SearchAnswer(kind="results", message="", listings=[candidate(url) for url in urls])
        with TemporaryDirectory() as directory:
            finder = CarFinderAgent(str(Path(directory) / "test.db"), "gpt-6.2-astra")
            finder.agent.model = ScriptedModel([(answer, urls, [])])
            finder.criteria_agent.model = ScriptedModel([(criteria(market("Toronto, Canada", city="Toronto")), [], [])])
            result = await finder.run(42, 42, "Find a Toyota RAV4 in Toronto, Canada", session_key="schedule-1")
            scheduled_session = finder._session(42, 42, "schedule-1")
            manual_session = finder._session(42, 42)
            scheduled_history = await scheduled_session.get_items()
            manual_history = await manual_session.get_items()
            scheduled_session.close()
            manual_session.close()
        self.assertEqual((result.outcome, result.result_count), ("results", 5))
        self.assertTrue(scheduled_history)
        self.assertEqual(manual_history, [])
