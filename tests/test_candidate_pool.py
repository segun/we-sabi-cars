import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from car_finder.agent import CarFinderAgent, SearchAnswer, _valid_listings, web_evidence
from car_finder.plans import PLANS
from car_finder.search_preferences import SearchContext
from test_market_search import ScriptedModel, candidate, criteria, market


GLE_URLS = [
    "https://www.whittenbrothers.com/auto/preowned-2021-mercedes-benz-gle-450/127110971/",
    "https://www.chattanoogaautosquare.com/used/Mercedes-Benz/2022-Mercedes-Benz-GLE-450-8a9186f5ac183c209a2751b282185cc3.htm",
    "https://www.landroverhuntington.com/used/Mercedes-Benz/2021-Mercedes-Benz-GLE-450-long-island-ny-7bfb0e78ac181f3d0fc7ccd95912474d.htm",
    "https://www.autostoday.com/cars-for-sale/used-cars/listing/4JGFB5KB8NA699763/2022-mercedes-benz-gle-gle450-4matic-santa-clarita-ca",
    "https://www.jdpower.com/inventory/2023/mercedes-benz/gle-gle-450/rochester-mn/4jgfb5kb0pa859198?dealercode=244480",
]


def sourced_answer(urls, *, location="Toronto, ON", country="CA"):
    return SearchAnswer(kind="results", message="", listings=[
        candidate(url, location).model_copy(update={"location_match": "match", "country_code": country})
        for url in urls
    ])


class CandidatePoolTests(unittest.IsolatedAsyncioTestCase):
    def finder(self, directory, place, **updates):
        finder = CarFinderAgent(str(Path(directory) / "test.db"), "test")
        interpreted = criteria(place).model_copy(update=updates)
        finder.criteria_agent.model = ScriptedModel([(interpreted, [], [])])
        return finder

    async def test_user_gle_example_returns_five_from_one_search_without_optional_questions(self):
        # The customer supplied these URLs. Provider responses are simulated.
        places = ["Ashland, Virginia", "Chattanooga, Tennessee", "Huntington, New York",
                  "Santa Clarita, California", "Rochester, Minnesota"]
        answer = SearchAnswer(kind="results", message="", listings=[
            candidate(url, location).model_copy(update={"title": "Mercedes-Benz GLE 450",
                "location_match": "match", "country_code": "US"})
            for url, location in zip(GLE_URLS, places)
        ])
        with TemporaryDirectory() as directory:
            finder = self.finder(directory, market("USA", country="US"), make="Mercedes-Benz", model="GLE 450",
                                 requirements=["Model years 2021 through 2023"])
            finder.agent.model = search = ScriptedModel([(answer, GLE_URLS, [])])
            reply = await finder.run(1, 1, "find me a GLE 450 2021-2023 from USA")
            self.assertEqual(reply.result_count, 5)
            self.assertEqual([item["url"] for item in reply.listings], GLE_URLS)
            self.assertEqual(len(finder.criteria_agent.model.inputs), 1)
            self.assertEqual(len(search.inputs), 1)
            self.assertIsNone(search.tool_snapshots[0][0].filters)
            config = search.inputs[0][-1]["content"]
            self.assertIn('"requirements": ["Model years 2021 through 2023"]', config)
            self.assertIn('"search_only_sites": []', config)
            self.assertNotIn("Useful starting points", config)
            self.assertIn("at least 20 distinct matching", search.instructions[0])
            self.assertNotIn("location", finder._agent_snapshot())

    async def test_cars_com_trace_returns_the_four_listings_without_exact_source_metadata(self):
        # The first two URLs and VINs come from the customer's trace; the others are test fixtures.
        urls = [
            "https://www.cars.com/vehicledetail/5a59c678-5600-4211-b0e0-05d11c1eb71f/",
            "https://www.cars.com/vehicledetail/4bee0aac-c22a-4c5e-88ab-58a6a2a9af7f/",
            "https://www.cars.com/vehicledetail/fixture-3/",
            "https://www.cars.com/vehicledetail/fixture-4/",
        ]
        answer = SearchAnswer(kind="results", message="", listings=[
            candidate(url, "Illinois").model_copy(update={"title": "2021 Mercedes-Benz GLE 450 4MATIC",
                "price": "$38,372 USD", "location_match": "match", "country_code": "US",
                "vin": ["4JGFB5KBXMA329560", "4JGFB5KB6MA474899", None, None][index]})
            for index, url in enumerate(urls)
        ])
        place = market("USA", country="US")
        with TemporaryDirectory() as directory:
            finder = CarFinderAgent(str(Path(directory) / "test.db"), "test")
            finder.preferences.save_context(1, SearchContext(make="Mercedes-Benz", model="GLE 450",
                market=place.model_dump(), sites=[], requirements=["2021–2023", "maximum price $50,000"]))
            interpreted = criteria(place, intent="refine_search", latest=False).model_copy(update={
                "make": "Mercedes-Benz", "model": "GLE 450", "site_action": "specified",
                "sites": ["cars.com"], "requirements": ["2021–2023", "maximum price $50,000"]})
            finder.criteria_agent.model = ScriptedModel([(interpreted, [], [])])
            search_page = "https://www.cars.com/shopping/mercedes_benz-gle_450/"
            finder.agent.model = search = ScriptedModel([(answer, [search_page], [])])
            with self.assertLogs("car_finder.agent", level="INFO") as logs:
                reply = await finder.run(1, 1, "search for it on cars.com")
            self.assertEqual([item["url"] for item in reply.listings], urls)
            self.assertEqual(reply.result_count, 4)
            self.assertEqual(reply.text.count("Listing link not independently confirmed"), 4)
            self.assertEqual(len(search.inputs), 1)
            self.assertEqual(search.tool_snapshots[0][0].filters.allowed_domains, ["cars.com"])
            self.assertIn('"requirements": ["2021–2023", "maximum price $50,000"]', search.inputs[0][-1]["content"])
            summary = next(record.details for record in logs.records if record.msg == "Search filtering completed")
            self.assertEqual((summary["candidate_count"], summary["screened_candidates"],
                              summary["source_unconfirmed_count"], summary["result_count"]), (4, 4, 4, 4))

    async def test_existing_site_question_continues_with_saved_requirements(self):
        with TemporaryDirectory() as directory:
            finder = CarFinderAgent(str(Path(directory) / "test.db"), "test")
            finder.preferences.save_context(1, SearchContext(pending="sites_choice", make="Mercedes-Benz",
                model="GLE 450", market=market("USA", country="US").model_dump(),
                requirements=["2021–2023", "maximum $45,000"]))
            finder.criteria_agent.model = interpreter = ScriptedModel([])
            finder.agent.model = search = ScriptedModel([(sourced_answer(GLE_URLS, country="US"), GLE_URLS, [])])
            reply = await finder.run(1, 1, "no")
            self.assertEqual(reply.result_count, 5)
            self.assertEqual(interpreter.inputs, [])
            self.assertEqual(len(search.inputs), 1)
            self.assertIn('"requirements": ["2021–2023", "maximum $45,000"]', search.inputs[0][-1]["content"])

    async def test_location_followup_preserves_requirements_from_first_interpretation(self):
        place = market("Japan", country="JP")
        first = criteria(None).model_copy(update={"location_in_latest_message": False,
                    "requirements": ["2020–2023", "less than 50,000 km"]})
        followup = criteria(place, intent="refine_search").model_copy(update={
            "requirements": ["2020–2023", "less than 50,000 km"]})
        urls = [f"https://dealer.example/vehicle/{i}" for i in range(5)]
        with TemporaryDirectory() as directory:
            finder = CarFinderAgent(str(Path(directory) / "test.db"), "test")
            finder.criteria_agent.model = interpreter = ScriptedModel([(first, [], []), (followup, [], [])])
            finder.agent.model = search = ScriptedModel([(sourced_answer(urls, location="Fukuoka", country="JP"), urls, [])])
            question = await finder.run(1, 1, "Toyota RAV4 2020–2023 under 50,000 km")
            self.assertIn("Where should I search", question.text)
            self.assertEqual(search.inputs, [])
            reply = await finder.run(1, 1, "Japan")
            self.assertEqual(reply.result_count, 5)
            self.assertEqual(len(interpreter.inputs), 2)
            self.assertEqual(len(search.inputs), 1)
            self.assertIn('"requirements": ["2020–2023", "less than 50,000 km"]', search.inputs[0][-1]["content"])
            self.assertIn("2020–2023", str(interpreter.inputs[1]))

    async def test_filters_entire_twenty_candidate_pool_without_another_search(self):
        urls = [f"https://market.example/listing/{i}" for i in range(20)]
        answer = sourced_answer(urls, location="Sandton", country="ZA")
        for item in answer.listings[:15]:
            item.location_match = "mismatch"
        with TemporaryDirectory() as directory:
            finder = self.finder(directory, market("South Africa", country="ZA"))
            finder.agent.model = search = ScriptedModel([(answer, urls, [])])
            reply = await finder.run(1, 1, "Toyota RAV4 South Africa")
            self.assertEqual([item["url"] for item in reply.listings], urls[15:])
            self.assertEqual(len(search.inputs), 1)

    async def test_twenty_candidates_without_per_listing_sources_still_yield_five(self):
        urls = [f"https://market.example/listing/{i}" for i in range(20)]
        with TemporaryDirectory() as directory:
            finder = self.finder(directory, market())
            finder.agent.model = search = ScriptedModel([
                (sourced_answer(urls), ["https://market.example/search"], []),
            ])
            reply = await finder.run(1, 1, "Toyota RAV4 Canada")
            self.assertEqual([item["url"] for item in reply.listings], urls[:5])
            self.assertEqual(reply.text.count("Listing link not independently confirmed"), 5)
            self.assertEqual(len(search.inputs), 1)

    async def test_refinement_preserves_constraints_and_new_search_replaces_them(self):
        place = market("USA", country="US")
        first = criteria(place).model_copy(update={"make": "Mercedes-Benz", "model": "GLE 450",
            "requirements": ["2021–2023", "maximum $45,000"]})
        refined = criteria(place, intent="refine_search", latest=False).model_copy(update={
            "make": "Mercedes-Benz", "model": "GLE 450", "requirements": ["2021–2023", "maximum $40,000"]})
        new = criteria(place).model_copy(update={"make": "Honda", "model": "Civic", "requirements": []})
        answer = sourced_answer(GLE_URLS, country="US")
        with TemporaryDirectory() as directory:
            finder = CarFinderAgent(str(Path(directory) / "test.db"), "test")
            finder.criteria_agent.model = interpreter = ScriptedModel([(first, [], []), (refined, [], []), (new, [], [])])
            finder.agent.model = search = ScriptedModel([(answer, GLE_URLS, []) for _ in range(3)])
            await finder.run(1, 1, "Find a GLE 450 2021–2023 in USA under $45,000")
            await finder.run(1, 1, "Make the budget $40,000")
            await finder.run(1, 1, "Find a Honda Civic in USA instead")
            self.assertEqual(len(interpreter.inputs), 3)
            self.assertEqual(len(search.inputs), 3)
            self.assertIn('"requirements": ["2021–2023", "maximum $40,000"]', search.inputs[1][-1]["content"])
            self.assertNotIn(GLE_URLS[0], json.dumps(search.inputs[1]))
            self.assertIn("never return a car with one of those VINs or URLs", search.instructions[1])
            self.assertIn('"requirements": []', search.inputs[2][-1]["content"])
            self.assertEqual(finder.preferences.context(1).requirements, [])

    async def test_fewer_than_five_candidates_does_not_trigger_retry(self):
        urls = [f"https://market.example/listing/{i}" for i in range(3)]
        with TemporaryDirectory() as directory:
            finder = self.finder(directory, market())
            finder.agent.model = search = ScriptedModel([(sourced_answer(urls), urls, [])])
            reply = await finder.run(1, 1, "Toyota RAV4 Canada")
            self.assertEqual(reply.result_count, 3)
            self.assertEqual(len(search.inputs), 1)

    async def test_search_model_assesses_geography_without_a_hardcoded_place_list(self):
        urls = [f"https://market.example/listing/{i}" for i in range(5)]
        places = ["Ikeja", "Lekki", "Abuja", "unknown", "Accra"]
        assessments = ["match", "match", "mismatch", "uncertain", "match"]
        countries = ["NG", "NG", "NG", None, "GH"]
        answer = SearchAnswer(kind="results", message="", listings=[
            candidate(url, place).model_copy(update={"location_match": assessment, "country_code": country})
            for url, place, assessment, country in zip(urls, places, assessments, countries)
        ])
        with TemporaryDirectory() as directory:
            finder = self.finder(directory, market("Lagos, Nigeria", country="NG", city="Lagos"))
            finder.agent.model = search = ScriptedModel([(answer, urls, [])])
            reply = await finder.run(1, 1, "Toyota RAV4 in Lagos, Nigeria")
            self.assertEqual([item["url"] for item in reply.listings], [urls[0], urls[1], urls[3]])
            self.assertIn("Confirm seller location", reply.text)
            self.assertEqual(len(search.inputs), 1)
            self.assertIn("geographic", search.instructions[0])

    async def test_source_site_and_vehicle_filters_are_applied_to_one_response(self):
        urls = [f"https://dealer.example/car/{i}" for i in range(8)]
        other = "https://blocked.example/car/9"
        no_source = "https://dealer.example/car/no-source"
        answer = sourced_answer(urls + [other, no_source])
        answer.listings[0].requirements_match = "mismatch"
        answer.listings[1].individual_listing = False
        answer.listings[2].vin = answer.listings[3].vin = "1VXBR12EXCP901214"
        with TemporaryDirectory() as directory:
            finder = self.finder(directory, market())
            finder.blacklist.save(["blocked.example"])
            finder.agent.model = search = ScriptedModel([(answer, urls + [other], [])])
            reply = await finder.run(1, 1, "Toyota RAV4 Canada")
            self.assertEqual([item["url"] for item in reply.listings], [urls[2], *urls[4:8]])
            self.assertNotIn(other, reply.text)
            self.assertNotIn(no_source, reply.text)
            self.assertEqual(len(search.inputs), 1)

    async def test_scheduled_search_excludes_previously_sent_urls_and_vins(self):
        urls = [f"https://market.example/listing/{i}" for i in range(20)]
        answer = sourced_answer(urls)
        with TemporaryDirectory() as directory:
            finder = self.finder(directory, market())
            finder.listing_history.record(1, [{"url": url} for url in urls[:-2]], scheduled=True)
            finder.agent.model = search = ScriptedModel([(answer, urls, [])])
            reply = await finder.run(1, 1, "Toyota RAV4 Canada", session_key="daily")
            self.assertEqual([item["url"] for item in reply.listings], urls[-2:])
            self.assertEqual(len(search.inputs), 1)

    def test_failed_web_search_does_not_count_as_evidence(self):
        url = "https://market.example/listing/1"
        responses = [{"output": [{"type": "web_search_call", "status": "failed", "action": {
            "type": "search", "sources": [{"url": url}],
        }}]}]
        self.assertEqual(web_evidence(responses), (set(), set()))
        self.assertEqual(_valid_listings(sourced_answer([url]), responses), [])

    def test_completed_web_search_without_source_list_can_still_return_a_candidate(self):
        url = "https://market.example/listing/1"
        response = {"output": [{"type": "web_search_call", "status": "completed",
                                "action": {"type": "search", "sources": []}}]}
        accepted = _valid_listings(sourced_answer([url]), [response])
        self.assertEqual([(listing.url, evidence) for listing, evidence in accepted], [(url, "unconfirmed")])

    def test_current_plan_limits_are_five_listings(self):
        self.assertEqual({plan.listings_per_result for plan in PLANS.values()}, {5})
        self.assertEqual(PLANS["tier2_monthly"].daily_results, 10)
