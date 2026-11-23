import json
from datetime import datetime, timedelta, timezone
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

from car_finder.accounts import Accounts
from car_finder.analytics import Analytics
from car_finder.agent import CarFinderAgent, Listing, ListingLocation, ListingLocations, SearchAnswer
from car_finder.database import Database
from car_finder.markets import SearchMarket
from car_finder.search_flow import SearchFlow, SearchInterpretation
from car_finder.search_preferences import SearchContext, SearchPreferences, normalize_site, parse_site_list, site_matches
from car_finder.service import ConversationService
from car_finder.website_store import WebsiteStore


def update(number, text, *, channel="telegram", user=42):
    return {"update_id": number, "_channel": channel, "message": {
        "chat": {"id": user, "type": "private"}, "from": {"id": user}, "text": text,
    }}


def market(label="USA", country="US"):
    return SearchMarket(scope="market", user_location=label, country_code=country,
                        city=None, region=None, restricted_sites=[])


def interpretation(*, make="Toyota", model="Camry", place=None, latest=False,
                   intent="new_search", sites=(), site_action="unspecified"):
    return SearchInterpretation(intent=intent, make=make, model=model, market=place,
        location_in_latest_message=latest, site_action=site_action, sites=list(sites))


def listing(url):
    return Listing(title="Toyota Camry", url=url, price="$25,000", mileage=None,
                   location="Dallas, TX", condition="Used", transmission=None, details=[], missing_details=[])


class ScriptedModel(Model):
    def __init__(self, steps):
        self.steps = list(steps)
        self.inputs = []
        self.tool_counts = []

    async def get_response(self, system_instructions, input, model_settings, tools, output_schema,
                           handoffs, tracing, **kwargs):
        self.inputs.append(input)
        self.tool_counts.append(len(tools))
        if not self.steps:
            raise AssertionError("Unexpected model call")
        answer, sources, opened = self.steps.pop(0)
        output = []
        if sources:
            output.append(ResponseFunctionWebSearch(id="search", type="web_search_call", status="completed",
                action=ActionSearch(type="search", sources=[ActionSearchSource(type="url", url=url) for url in sources])))
        for index, url in enumerate(opened):
            output.append(ResponseFunctionWebSearch(id=f"open_{index}", type="web_search_call", status="completed",
                action=ActionOpenPage(type="open_page", url=url)))
        output.append(ResponseOutputMessage(id="message", type="message", role="assistant", status="completed",
            content=[ResponseOutputText(type="output_text", text=answer.model_dump_json(), annotations=[])]))
        return ModelResponse(output=output, usage=Usage(input_tokens=10, output_tokens=6), response_id="response")

    async def stream_response(self, *args, **kwargs):
        if False:
            yield None


class PreferencesTests(unittest.TestCase):
    def test_domain_validation_and_subdomain_boundaries(self):
        self.assertEqual(parse_site_list("https://www.cars.com/search/, cargurus.com"), ["cars.com", "cargurus.com"])
        self.assertIsNone(parse_site_list("cars.com, not a domain"))
        self.assertIsNone(normalize_site("https://cars.com@attacker.com/"))
        self.assertIsNone(normalize_site("127.0.0.1"))
        self.assertTrue(site_matches("www.cars.com", "cars.com"))
        self.assertFalse(site_matches("cars.com.attacker.com", "cars.com"))
        self.assertFalse(site_matches("other.oav.io", "app.oav.io"))

    def test_preferences_persist_per_account_and_defaults_can_be_changed(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "test.db"
            first = SearchPreferences(Database(path))
            self.assertTrue(first.add_location(42, market()))
            self.assertFalse(first.add_location(42, market("usa")))
            first.add_sites(42, ["cars.com", "cargurus.com"])
            self.assertTrue(first.set_default_sites(42, True))
            key = first.locations(42)[0]["location_key"]
            first.set_default_location(42, key)
            second = SearchPreferences(Database(path))
            self.assertEqual(second.default_location(42).user_location, "USA")
            self.assertEqual(second.sites(42), ["cars.com", "cargurus.com"])
            self.assertTrue(second.use_default_sites(42))
            self.assertEqual(second.sites(43), [])
            second.remove_site(42, "cars.com")
            second.remove_site(42, "cargurus.com")
            self.assertFalse(second.use_default_sites(42))

    def test_selected_defaults_do_not_expand_or_partially_remove(self):
        with TemporaryDirectory() as directory:
            preferences = SearchPreferences(Database(Path(directory) / "test.db"))
            preferences.add_sites(42, ["cars.com", "cargurus.com", "autotrader.com"])
            self.assertTrue(preferences.set_selected_default_sites(42, ["cars.com", "autotrader.com"]))
            self.assertEqual(preferences.default_sites(42), ["cars.com", "autotrader.com"])
            preferences.add_sites(42, ["example.com"])
            self.assertEqual(preferences.default_sites(42), ["cars.com", "autotrader.com"])
            self.assertFalse(preferences.remove_sites(42, ["cars.com", "not-saved.com"]))
            self.assertEqual(preferences.default_sites(42), ["cars.com", "autotrader.com"])
            self.assertTrue(preferences.remove_sites(42, ["cars.com", "autotrader.com"]))
            self.assertEqual(preferences.sites(42), ["cargurus.com", "example.com"])
            self.assertFalse(preferences.use_default_sites(42))
            self.assertEqual(preferences.default_sites(42), [])
            self.assertTrue(preferences.set_default_sites(42, True))
            preferences.add_sites(42, ["cars.com"])
            self.assertEqual(set(preferences.default_sites(42)), {"cargurus.com", "example.com", "cars.com"})

    def test_scheduled_and_new_searches_use_only_selected_defaults(self):
        with TemporaryDirectory() as directory:
            preferences = SearchPreferences(Database(Path(directory) / "test.db"))
            preferences.add_sites(42, ["cars.com", "cargurus.com"])
            preferences.set_selected_default_sites(42, ["cars.com"])
            flow = SearchFlow(preferences)
            for scheduled in (False, True):
                context = SearchContext(make="Toyota", model="Camry", market=market().model_dump())
                self.assertIsNone(flow.advance(42, context, scheduled=scheduled))
                self.assertEqual(context.sites, ["cars.com"])
                explicit = SearchContext(make="Toyota", model="Camry", market=market().model_dump(),
                                         sites=["cargurus.com"])
                self.assertIsNone(flow.advance(42, explicit, scheduled=scheduled))
                self.assertEqual(explicit.sites, ["cargurus.com"])


class SearchConversationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        path = Path(self.temp.name) / "test.db"
        self.database = Database(path)
        self.accounts = Accounts(self.database)
        self.accounts.get_or_create(42, 42)
        self.accounts.save_name(42, "Olu")
        self.accounts.save_email(42, "olu@example.com")
        self.accounts.set_plan(42, "tier1_weekly", datetime.now(timezone.utc) + timedelta(days=1))
        self.finder = CarFinderAgent(str(path), "test", database=self.database)
        self.service = ConversationService(self.finder, accounts=self.accounts)

    def configure_results(self, runs=1):
        allowed = [f"https://www.cars.com/vehicledetail/{number}" for number in range(3)] + [
            f"https://www.cargurus.com/Cars/listing/{number}" for number in range(3, 5)]
        rejected = ["https://app.oav.io/car/1", "https://cars.com.attacker.com/car/2"]
        answer = SearchAnswer(kind="results", message="", listings=[listing(url) for url in allowed + rejected])
        checked = ListingLocations(locations=[ListingLocation(url=url, location="Dallas, TX") for url in allowed])
        self.finder.agent.model = ScriptedModel([(answer, allowed + rejected, []) for _ in range(runs)])
        self.finder.location_agent.model = ScriptedModel([(checked, allowed, allowed) for _ in range(runs)])
        return allowed, rejected

    async def test_manage_sites_by_number_or_domain_without_partial_changes(self):
        async def send(number, text):
            return (await self.service.respond(update(number, text)))[1]

        self.assertIn("Saved sites", await send(1, "/sites add cars.com, cargurus.com, autotrader.com"))
        self.assertIn("default search sites", await send(2, "/sites default 1,3"))
        self.assertEqual(self.finder.preferences.default_sites(42), ["cars.com", "autotrader.com"])
        listed = await send(3, "/sites")
        self.assertIn("1. cars.com (default)", listed)
        self.assertIn("2. cargurus.com", listed)
        self.assertIn("Nothing was changed", await send(4, "/sites remove 1, missing.com"))
        self.assertEqual(len(self.finder.preferences.sites(42)), 3)
        self.assertIn("Removed", await send(5, "/sites remove cars.com, 3"))
        self.assertEqual(self.finder.preferences.sites(42), ["cargurus.com"])
        self.assertEqual(self.finder.preferences.default_sites(42), [])
        self.assertIn("used by default", await send(6, "/sites default all"))
        self.assertIn("no longer the default", await send(7, "/sites default off"))
        self.assertEqual(self.finder.preferences.sites(42), ["cargurus.com"])
        self.assertIn("Removed", await send(8, "/sites remove all"))
        self.assertEqual(self.finder.preferences.sites(42), [])
        self.assertEqual(self.accounts.used_today(42), 0)

    async def test_location_commands_accept_new_and_saved_locations_without_using_search_quota(self):
        analytics = Analytics(self.database)
        self.service.analytics = analytics
        lagos = SearchMarket(scope="market", user_location="Lagos, Nigeria", country_code="NG",
                             city="Lagos", region=None, restricted_sites=[])
        self.finder.criteria_agent.model = ScriptedModel([(interpretation(place=lagos, latest=True), [], [])])
        _, reply = await self.service.respond(update(10, "/locations default Lagos, Nigeria"))
        self.assertIn("now your default", reply)
        self.assertEqual(self.finder.preferences.default_location(42).user_location, "Lagos, Nigeria")
        _, warning = await self.service.respond(update(11, "/locations default Lagos"))
        self.assertIn("unambiguous country", warning)
        self.assertEqual(self.finder.preferences.default_location(42).user_location, "Lagos, Nigeria")
        self.assertIn("cleared", (await self.service.respond(update(12, "/locations default off")))[1])
        self.assertIn("now your default", (await self.service.respond(update(13, "/locations default lagos, nigeria")))[1])
        self.assertEqual(len(self.finder.criteria_agent.model.inputs), 1)
        self.assertIn("Removed", (await self.service.respond(update(14, "/locations remove Lagos, Nigeria")))[1])
        self.assertIsNone(self.finder.preferences.default_location(42))
        self.assertEqual(self.accounts.used_today(42), 0)
        with self.database.transaction() as q:
            event = q.execute("SELECT outcome, input_tokens, output_tokens FROM usage_events").fetchone()
        self.assertEqual(event["outcome"], "preference_location")
        self.assertEqual((event["input_tokens"], event["output_tokens"]), (10, 6))

    async def test_manual_and_scheduled_agent_searches_use_the_selected_site_subset(self):
        preferences = self.finder.preferences
        preferences.add_location(42, market())
        preferences.set_default_location(42, preferences.locations(42)[0]["location_key"])
        preferences.add_sites(42, ["cars.com", "cargurus.com"])
        preferences.set_selected_default_sites(42, ["cars.com"])
        urls = [f"https://cars.com/car/{number}" for number in range(5)]
        answer = SearchAnswer(kind="results", message="", listings=[listing(url) for url in urls])
        checked = ListingLocations(locations=[ListingLocation(url=url, location="Dallas, TX") for url in urls])
        self.finder.criteria_agent.model = ScriptedModel([(interpretation(), [], []) for _ in range(2)])
        self.finder.agent.model = ScriptedModel([(answer, urls, []) for _ in range(2)])
        self.finder.location_agent.model = ScriptedModel([(checked, urls, urls) for _ in range(2)])

        manual = await self.finder.run(42, 42, "Find a Toyota Camry")
        scheduled = await self.finder.run(42, 42, "Find a Toyota Camry", session_key="daily-1")
        for result in (manual, scheduled):
            self.assertEqual(result.result_count, 5)
            self.assertIn("Sites: cars.com", result.text)
        for input in self.finder.agent.model.inputs:
            self.assertIn('"search_only_sites": ["cars.com"]', input[-1]["content"])

    async def test_multi_site_flow_saved_choices_and_default_reuse(self):
        allowed, rejected = self.configure_results(runs=3)
        self.finder.criteria_agent.model = ScriptedModel([
            (interpretation(place=market(), latest=True, sites=["cars.com", "cargurus.com"], site_action="specified"), [], []),
            (interpretation(make="Honda", model="Accord"), [], []),
            (interpretation(make="Honda", model="Accord"), [], []),
        ])
        _, first = await self.service.respond(update(1, "Find a Toyota Camry in USA on cars.com, cargurus.com"))
        self.assertIn("default search location", first.text)
        self.assertEqual(len(self.finder.agent.model.inputs), 0)
        _, second = await self.service.respond(update(2, "no"))
        self.assertIn("saved sites by default", second.text)
        self.assertEqual(self.accounts.used_today(42), 0)
        _, result = await self.service.respond(update(3, "no"))
        self.assertEqual(result.reservation_id, "telegram:3")
        self.service.finish_delivery(result, delivered=True)
        for url in allowed:
            self.assertIn(url, result.text)
        for url in rejected:
            self.assertNotIn(url, result.text)
        self.assertIn('"search_only_sites": ["cars.com", "cargurus.com"]',
                      self.finder.agent.model.inputs[0][-1]["content"])

        _, question = await self.service.respond(update(4, "Find a Honda Accord"))
        self.assertIn("saved location", question.text)
        _, listed = await self.service.respond(update(5, "/locations"))
        self.assertIn("1. USA", listed)
        _, sites_question = await self.service.respond(update(6, "1"))
        self.assertIn("Use your saved sites", sites_question.text)
        _, second_result = await self.service.respond(update(7, "yes"))
        self.service.finish_delivery(second_result, delivered=True)
        self.assertIn("Sites: cars.com, cargurus.com", second_result.text)

        self.assertIn("now your default", (await self.service.respond(update(8, "/locations default 1")))[1])
        self.assertIn("used by default", (await self.service.respond(update(9, "/sites default on")))[1])
        await self.service.respond(update(10, "/new"))
        _, default_result = await self.service.respond(update(11, "Find a Honda Accord"))
        self.assertIn("Search location: USA", default_result.text)
        self.assertIn("Sites: cars.com, cargurus.com", default_result.text)
        self.assertEqual(len(self.finder.agent.model.inputs), 3)

    async def test_missing_model_and_no_preferred_sites_continue_without_restriction(self):
        self.finder.criteria_agent.model = ScriptedModel([
            (interpretation(make="Toyota", model=None, place=market(), latest=True), [], []),
            (interpretation(make="Toyota", model="Camry", intent="refine_search"), [], []),
        ])
        urls = ["https://cars.com/car/1", "https://app.oav.io/car/2"] + [
            f"https://cars.com/car/{number}" for number in range(3, 6)]
        answer = SearchAnswer(kind="results", message="", listings=[listing(url) for url in urls])
        verified = ListingLocations(locations=[ListingLocation(url=url, location="Dallas, TX") for url in urls])
        self.finder.agent.model = ScriptedModel([(answer, urls, [])])
        self.finder.location_agent.model = ScriptedModel([(verified, urls, urls)])
        _, model_question = await self.service.respond(update(20, "Find a Toyota in USA"))
        self.assertIn("What model", model_question.text)
        _, location_question = await self.service.respond(update(21, "Camry"))
        self.assertIn("default search location", location_question.text)
        _, sites_question = await self.service.respond(update(22, "yes"))
        self.assertIn("preferred sites", sites_question.text)
        self.assertEqual(len(self.finder.agent.model.inputs), 0)
        _, result = await self.service.respond(update(23, "no"))
        self.assertIn("Sites: Any suitable site", result.text)
        self.assertIn(urls[0], result.text)
        self.assertIn(urls[1], result.text)

    async def test_website_messages_support_the_same_questions_and_site_management(self):
        store = WebsiteStore(self.database)
        token = store.register("Website user", "web@example.com", "password-123")
        website_user = store.session(token)["user_id"]
        self.finder.criteria_agent.model = ScriptedModel([
            (interpretation(place=market(), latest=True), [], []),
        ])
        _, first = await self.service.respond(update(30, "Find a Toyota Camry in USA", channel="website", user=website_user))
        self.assertIn("default search location", first.text)
        _, question = await self.service.respond(update(31, "no", channel="website", user=website_user))
        self.assertIn("preferred sites", question.text)
        _, sites = await self.service.respond(update(32, "cars.com, cargurus.com", channel="website", user=website_user))
        self.assertIn("saved sites by default", sites.text)
        _, listed = await self.service.respond(update(33, "/sites", channel="website", user=website_user))
        self.assertIn("1. cars.com", listed)
        self.assertIn("2. cargurus.com", listed)
        self.assertEqual(self.finder.preferences.sites(42), [])

    async def test_scheduled_search_missing_location_never_uses_web_search(self):
        self.finder.criteria_agent.model = ScriptedModel([(interpretation(), [], [])])
        self.finder.agent.model = ScriptedModel([])
        result = await self.finder.run(42, 42, "Find a Toyota Camry", session_key="schedule-1")
        self.assertIn("add a search location", result.text)
        self.assertEqual(self.finder.agent.model.inputs, [])

    async def test_invalid_explicit_location_does_not_fall_back_to_saved_default(self):
        self.finder.preferences.add_location(42, market("Nigeria", "NG"))
        key = self.finder.preferences.locations(42)[0]["location_key"]
        self.finder.preferences.set_default_location(42, key)
        ambiguous = SearchMarket(scope="market", user_location="Paris", country_code=None,
                                 region=None, city="Paris", restricted_sites=[])
        self.finder.criteria_agent.model = ScriptedModel([
            (interpretation(place=ambiguous, latest=True), [], []),
        ])
        self.finder.agent.model = ScriptedModel([])
        _, response = await self.service.respond(update(40, "Find a Toyota Camry in Paris"))
        self.assertIn("Where should I search", response.text)
        self.assertEqual(self.finder.agent.model.inputs, [])

    async def test_declining_stored_sites_searches_across_marketplaces(self):
        self.finder.preferences.add_location(42, market())
        self.finder.preferences.set_default_location(42, self.finder.preferences.locations(42)[0]["location_key"])
        self.finder.preferences.add_sites(42, ["cars.com"])
        self.finder.criteria_agent.model = ScriptedModel([(interpretation(), [], [])])
        urls = ["https://cars.com/car/1", "https://app.oav.io/car/2"] + [
            f"https://cars.com/car/{number}" for number in range(3, 6)]
        answer = SearchAnswer(kind="results", message="", listings=[listing(url) for url in urls])
        checked = ListingLocations(locations=[ListingLocation(url=url, location="Dallas, TX") for url in urls])
        self.finder.agent.model = ScriptedModel([(answer, urls, [])])
        self.finder.location_agent.model = ScriptedModel([(checked, urls, urls)])
        _, question = await self.service.respond(update(41, "Find a Toyota Camry"))
        self.assertIn("Use your saved sites", question.text)
        _, result = await self.service.respond(update(42, "no"))
        self.assertIn("Sites: Any suitable site", result.text)
        self.assertIn(urls[1], result.text)

    async def test_entering_a_new_location_when_old_location_has_no_default(self):
        self.finder.preferences.add_location(42, market("Nigeria", "NG"))
        self.finder.preferences.add_sites(42, ["autotrader.ca"])
        self.finder.preferences.set_default_sites(42, True)
        self.finder.criteria_agent.model = ScriptedModel([
            (interpretation(), [], []),
            (interpretation(place=market("Canada", "CA"), latest=True, intent="refine_search"), [], []),
        ])
        urls = [f"https://autotrader.ca/car/{number}" for number in range(5)]
        cars = [listing(url).model_copy(update={"location": "Toronto, ON"}) for url in urls]
        answer = SearchAnswer(kind="results", message="", listings=cars)
        checked = ListingLocations(locations=[ListingLocation(url=url, location="Toronto, ON") for url in urls])
        self.finder.agent.model = ScriptedModel([(answer, urls, [])])
        self.finder.location_agent.model = ScriptedModel([(checked, urls, urls)])
        _, question = await self.service.respond(update(45, "Find a Toyota Camry"))
        self.assertIn("Nigeria", question.text)
        _, new_default = await self.service.respond(update(46, "Canada"))
        self.assertIn("Canada as your default", new_default.text)
        _, result = await self.service.respond(update(47, "yes"))
        self.assertIn("Search location: Canada", result.text)
        self.assertEqual(self.finder.preferences.default_location(42).user_location, "Canada")

    async def test_invalid_site_does_not_silently_use_saved_default(self):
        self.finder.preferences.add_location(42, market())
        self.finder.preferences.set_default_location(42, self.finder.preferences.locations(42)[0]["location_key"])
        self.finder.preferences.add_sites(42, ["cargurus.com"])
        self.finder.preferences.set_default_sites(42, True)
        self.finder.criteria_agent.model = ScriptedModel([
            (interpretation(site_action="specified", sites=["cars.com"]), [], []),
        ])
        self.finder.agent.model = ScriptedModel([])
        _, response = await self.service.respond(update(43, "Find a Toyota Camry on cars dot com"))
        self.assertIn("valid website domain", response.text)
        self.assertEqual(self.finder.agent.model.inputs, [])

    async def test_explicit_site_is_kept_even_if_model_misclassifies_the_restriction(self):
        self.finder.preferences.add_location(42, market())
        self.finder.preferences.set_default_location(42, self.finder.preferences.locations(42)[0]["location_key"])
        self.finder.preferences.add_sites(42, ["cars.com"])
        self.finder.preferences.set_default_sites(42, True)
        self.finder.criteria_agent.model = ScriptedModel([
            (interpretation(site_action="unrestricted"), [], []),
        ])
        allowed = [f"https://cars.com/car/{number}" for number in range(5)]
        rejected = "https://app.oav.io/car/2"
        answer = SearchAnswer(kind="results", message="", listings=[listing(url) for url in allowed + [rejected]])
        checked = ListingLocations(locations=[ListingLocation(url=url, location="Dallas, TX") for url in allowed])
        self.finder.agent.model = ScriptedModel([(answer, allowed + [rejected], [])])
        self.finder.location_agent.model = ScriptedModel([(checked, allowed, allowed)])
        _, result = await self.service.respond(update(44, "Find a Toyota Camry on cars.com"))
        self.assertTrue(all(url in result.text for url in allowed))
        self.assertNotIn(rejected, result.text)

    async def test_scheduled_search_never_ignores_an_invalid_requested_site(self):
        self.finder.criteria_agent.model = ScriptedModel([
            (interpretation(place=market(), latest=True, site_action="specified", sites=["cars.com"]), [], []),
        ])
        self.finder.agent.model = ScriptedModel([])
        result = await self.finder.run(42, 42, "Find a Toyota Camry in USA on cars dot com", session_key="schedule-2")
        self.assertIn("valid website domains", result.text)
        self.assertEqual(self.finder.agent.model.inputs, [])

    async def test_openai_preflight_uses_the_structured_schema_without_web_tools(self):
        requests = []
        output = interpretation(make="Toyota", model=None, place=market(), latest=True)

        def handle(request):
            requests.append(json.loads(request.content))
            return httpx2.Response(200, json={
                "id": "resp_test", "object": "response", "created_at": 1, "model": "gpt-6.2-astra",
                "parallel_tool_calls": True, "tool_choice": "auto", "tools": [], "output": [
                    {"type": "message", "id": "msg_test", "role": "assistant", "status": "completed",
                     "content": [{"type": "output_text", "text": output.model_dump_json(), "annotations": []}]},
                ], "usage": {"input_tokens": 10, "output_tokens": 10, "total_tokens": 20,
                             "input_tokens_details": {"cached_tokens": 0},
                             "output_tokens_details": {"reasoning_tokens": 0}},
            })

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as transport:
            client = AsyncOpenAI(api_key="test", http_client=transport, max_retries=0)
            self.finder.criteria_agent.model = OpenAIResponsesModel("gpt-6.2-astra", client)
            self.finder.agent.model = ScriptedModel([])
            result = await self.finder.run(42, 42, "Find a Toyota in USA")
        self.assertIn("What model", result.text)
        self.assertEqual(requests[0].get("tools", []), [])
        self.assertEqual(requests[0]["text"]["format"]["type"], "json_schema")
        self.assertEqual(self.finder.agent.model.inputs, [])
