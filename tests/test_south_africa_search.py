import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import uuid
from unittest.mock import AsyncMock, patch

from car_finder.accounts import Accounts
from car_finder.agent import CarFinderAgent, ListingLocation, ListingLocations, SearchAnswer, _valid_listings
from car_finder.app_logging import LogStore, SharedLogHandler, reset_log_context, set_log_context
from car_finder.database import Database
from car_finder.listing_history import clean_listing_url, listing_url_key
from car_finder.markets import SearchMarket, listing_matches_market
from car_finder.search_flow import SearchInterpretation, is_repeat_search
from car_finder.search_preferences import SearchContext
from car_finder.service import ConversationService, worker
from car_finder.storage import Inbox
from car_finder.website_store import WebsiteStore
from test_market_search import ScriptedModel, candidate, market


def update(number, text):
    return {"update_id": number, "message": {
        "chat": {"id": 42, "type": "private"}, "from": {"id": 42}, "text": text,
    }}


class SouthAfricanGeographyTests(unittest.TestCase):
    def test_listing_locations_are_recognized_without_assuming_the_country_from_the_site(self):
        south_africa = market("South Africa", country="ZA")
        for location in ("Durban Central", "Bredell", "Meyerton Central", "Gauteng, Kempton Park",
                         "Durban, KwaZulu-Natal", "Robertsham, Johannesburg"):
            with self.subTest(location=location):
                self.assertTrue(listing_matches_market(location, south_africa))
        for location in ("Durban", "Durban, Manitoba", "Lagos, Nigeria", "Unknown"):
            with self.subTest(location=location):
                self.assertFalse(listing_matches_market(location, south_africa))

    def test_marketplace_search_pages_are_not_individual_listings(self):
        urls = ["https://www.autotrader.co.za/cars-for-sale/toyota/prius",
                "https://www.cars.co.za/usedcars/Toyota/Prius/",
                "https://www.autotrader.co.za/car-for-sale/toyota/prius/hybrid/28231436"]
        answer = SearchAnswer(kind="results", message="", listings=[candidate(url, "Durban Central") for url in urls])
        evidence = [{"output": [{"type": "web_search_call", "action": {
            "type": "search", "sources": [{"url": url} for url in urls],
        }}]}]
        accepted = _valid_listings(answer, evidence, market("South Africa", country="ZA"))
        self.assertEqual([item.url for item, _ in accepted], [urls[2]])

    def test_model_added_markdown_citations_are_removed_without_accepting_a_different_url(self):
        url = "https://www.autotrader.co.za/car-for-sale/toyota/prius/hybrid/28231436"
        decorated = f"{url} ([autotrader.co.za]({url}))"
        self.assertEqual(clean_listing_url(decorated), url)
        self.assertEqual(listing_url_key(decorated), listing_url_key(url))
        self.assertEqual(candidate(decorated).url, url)
        self.assertEqual(ListingLocation(url=decorated, location="Durban Central").url, url)
        self.assertIsNone(clean_listing_url(f"{url} ([other](https://other.example/car))"))
        self.assertIsNone(listing_url_key("https://example.com/car another"))
        encoded = "https://autochek.africa/ng/cars-for-sale/toyota/prius-%28phev%29/id123"
        unencoded = "https://autochek.africa/ng/cars-for-sale/toyota/prius-(phev)/id123"
        self.assertEqual(listing_url_key(encoded), listing_url_key(unencoded))
        self.assertEqual(clean_listing_url(f"{encoded} ([autochek.africa]({unencoded}))"), encoded)

    def test_only_unqualified_retries_reuse_the_previous_search(self):
        for text in ("try again", "Please try searching again", "retry", "show me more results"):
            self.assertTrue(is_repeat_search(text), text)
        for text in ("try again in Nigeria", "find a Honda instead", "try again on cars.com"):
            self.assertFalse(is_repeat_search(text), text)


class SouthAfricanConversationTests(unittest.IsolatedAsyncioTestCase):
    async def test_website_worker_delivers_three_south_african_listings(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "test.db"
            database = Database(path)
            accounts, inbox = Accounts(database), Inbox(path)
            store = WebsiteStore(database)
            token = store.register("Olu", "website@example.com", "password-123")
            user_id = store.session(token)["user_id"]
            finder = CarFinderAgent(str(path), "test", database=database)
            finder.preferences.add_location(user_id, market("Nigeria", country="NG"))
            finder.preferences.set_default_location(user_id, finder.preferences.locations(user_id)[0]["location_key"])
            interpreted = SearchInterpretation(intent="new_search", make="Toyota", model="Prius",
                market=market("South Africa", country="ZA"), location_in_latest_message=True,
                site_action="unspecified", sites=[])
            finder.criteria_agent.model = ScriptedModel([(interpreted, [], [])])
            urls = ["https://www.autotrader.co.za/car-for-sale/toyota/prius/hybrid/28231436",
                    "https://www.autotrader.co.za/car-for-sale/toyota/prius/hsd/28634706",
                    "https://www.autotrader.co.za/car-for-sale/toyota/prius/hybrid/28596963"]
            places = ["Durban Central", "Bredell", "Meyerton Central"]
            answer = SearchAnswer(kind="results", message="", listings=[
                candidate(url, location) for url, location in zip(urls, places)])
            none = SearchAnswer(kind="no_results", message="", listings=[])
            finder.agent.model = ScriptedModel([(answer, urls, []), (none, [], []), (none, [], [])])
            checked = ListingLocations(locations=[ListingLocation(url=url, location=location)
                                                  for url, location in zip(urls, places)])
            finder.location_agent.model = ScriptedModel([(checked, urls, urls)])
            service = ConversationService(finder, accounts=accounts)
            task = asyncio.create_task(worker(inbox, service, None, store))
            try:
                store.enqueue(user_id, "a toyota prius from South Africa", str(uuid.uuid4()))
                async with asyncio.timeout(6):
                    while len(store.messages(user_id)[0]) < 2:
                        await asyncio.sleep(.03)
                store.enqueue(user_id, "no", str(uuid.uuid4()))
                async with asyncio.timeout(6):
                    while len(store.messages(user_id)[0]) < 4:
                        await asyncio.sleep(.03)
                messages, pending = store.messages(user_id)
                self.assertFalse(pending)
                self.assertIn("Found: 3 listings", messages[-1]["text"])
                self.assertTrue(all(url in messages[-1]["text"] for url in urls))
                self.assertEqual(accounts.used_today(user_id), 1)
                _, recorded_urls = finder.listing_history.snapshot(user_id)
                self.assertEqual(set(recorded_urls), set(urls))
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                inbox.close()

    async def test_photo_search_is_localized_and_extracts_verified_listing_links(self):
        with TemporaryDirectory() as directory:
            finder = CarFinderAgent(str(Path(directory) / "test.db"), "test")
            interpreted = SearchInterpretation(intent="new_search", make="Toyota", model="Prius",
                market=market("South Africa", country="ZA"), location_in_latest_message=True,
                site_action="unspecified", sites=[])
            finder.criteria_agent.model = ScriptedModel([(interpreted, [], [])])
            url = "https://www.autotrader.co.za/car-for-sale/toyota/prius/hybrid/28231436"
            wrong = "https://jiji.ng/lagos/cars/wrong-location"
            answer = SearchAnswer(kind="results", message="", listings=[
                candidate(url, "Durban Central"), candidate(wrong, "Lagos, Nigeria")])
            none = SearchAnswer(kind="no_results", message="", listings=[])
            finder.photo_agent.model = search = ScriptedModel([(answer, [url, wrong], []), (none, [], []), (none, [], [])])
            checked = ListingLocations(locations=[ListingLocation(url=url, location="Durban Central"),
                                                  ListingLocation(url=wrong, location="Lagos, Nigeria")])
            finder.location_agent.model = ScriptedModel([(checked, [url, wrong], [url, wrong])])
            photo = {"url": "https://images.example/prius.jpg", "caption": "2022 Toyota RAV4\n" + url}
            with patch("car_finder.agent.ListingPhotoExtractor") as extractor:
                extractor.return_value.extract = AsyncMock(return_value=[photo])
                result = await finder.run(42, 42, "Find a Toyota Prius in South Africa", photos=True, session_key="daily")
                extractor.return_value.extract.assert_awaited_once_with([("2022 Toyota RAV4", url)])
            self.assertEqual(result.result_count, 1)
            self.assertEqual(result.photos, [photo])
            self.assertEqual(search.tool_snapshots[0][0].user_location,
                             {"type": "approximate", "country": "ZA"})
            self.assertIsNone(search.tool_snapshots[0][0].search_content_types)

    async def test_retry_recovers_location_from_a_conversation_already_corrupted_by_old_code(self):
        with TemporaryDirectory() as directory:
            database = Database(Path(directory) / "test.db")
            accounts = Accounts(database)
            accounts.get_or_create(42, 42)
            accounts.save_name(42, "Olu")
            accounts.save_email(42, "olu@example.com")
            finder = CarFinderAgent(database.target, "test", database=database)
            finder.preferences.add_location(42, market("Nigeria", country="NG"))
            finder.preferences.add_location(42, market("South Africa", country="ZA"))
            finder.preferences.set_default_location(42, finder.preferences.locations(42)[0]["location_key"])
            # This is the state already written by the old retry bug: it
            # replaced South Africa with the Nigeria default and stored no origin.
            finder.preferences.save_context(42, SearchContext(make="Toyota", model="Prius",
                market=market("Nigeria", country="NG").model_dump(), sites=[]))
            session = finder._session(42, 42)
            await session.add_items([
                {"role": "user", "content": "a toyota prius from South Africa"},
                {"role": "assistant", "content": "Do you have preferred sites?"},
                {"role": "user", "content": "no"},
                {"role": "assistant", "content": "I could not verify five listings."},
                {"role": "user", "content": "try again"},
                {"role": "assistant", "content": "Do you have preferred sites?"},
                {"role": "user", "content": "no"},
                {"role": "assistant", "content": "I could verify only 3 of the 5 listings."},
            ])
            session.close()
            url = "https://www.autotrader.co.za/car-for-sale/toyota/prius/hybrid/28231436"
            answer = SearchAnswer(kind="results", message="", listings=[candidate(url, "Durban Central")])
            none = SearchAnswer(kind="no_results", message="", listings=[])
            verified = ListingLocations(locations=[ListingLocation(url=url, location="Durban Central")])
            finder.agent.model = search = ScriptedModel([(answer, [url], []), (none, [], []), (none, [], [])])
            finder.location_agent.model = ScriptedModel([(verified, [url], [url])])
            _, delivery = await ConversationService(finder, accounts=accounts).respond(update(100, "try again"))
            self.assertIn("Search location: South Africa", delivery.text)
            self.assertIn(url, delivery.text)
            self.assertIn('"country_code": "ZA"', search.inputs[0][-1]["content"])
            self.assertEqual(finder.preferences.context(42).market_origin, "recovered_explicit")
            self.assertEqual(finder.preferences.default_location(42).user_location, "Nigeria")

    async def test_legacy_recovery_does_not_override_a_later_new_search_without_location(self):
        with TemporaryDirectory() as directory:
            finder = CarFinderAgent(str(Path(directory) / "test.db"), "test")
            finder.preferences.add_location(42, market("South Africa", country="ZA"))
            context = SearchContext(make="Honda", model="Accord", market=market("Nigeria", country="NG").model_dump())
            dialogue = [{"role": "user", "content": "Find a Toyota Prius in South Africa"},
                        {"role": "user", "content": "Find a Honda Accord"}]
            self.assertFalse(finder.search_flow.recover_retry_market(42, context, dialogue))
            self.assertEqual(context.market["user_location"], "Nigeria")

    async def test_three_results_and_retry_keep_south_africa_even_with_nigeria_as_default(self):
        with TemporaryDirectory() as directory:
            database = Database(Path(directory) / "test.db")
            accounts = Accounts(database)
            accounts.get_or_create(42, 42)
            accounts.save_name(42, "Olu")
            accounts.save_email(42, "olu@example.com")
            accounts.set_plan(42, "tier1_weekly", datetime.now(timezone.utc) + timedelta(days=1))
            finder = CarFinderAgent(database.target, "test", database=database)
            finder.preferences.add_location(42, market("Nigeria", country="NG"))
            finder.preferences.set_default_location(42, finder.preferences.locations(42)[0]["location_key"])
            interpretation = SearchInterpretation(intent="new_search", make="Toyota", model="Prius",
                market=market("South Africa", country="ZA"), location_in_latest_message=True,
                site_action="unspecified", sites=[])
            finder.criteria_agent.model = interpreter = ScriptedModel([(interpretation, [], [])])
            urls = ["https://www.autotrader.co.za/car-for-sale/toyota/prius/hybrid/28231436",
                    "https://www.autotrader.co.za/car-for-sale/toyota/prius/hsd/28634706",
                    "https://www.autotrader.co.za/car-for-sale/toyota/prius/hybrid/28596963"]
            wrong = "https://jiji.ng/lagos/cars/toyota-prius-123"
            category = "https://www.cars.co.za/usedcars/Toyota/Prius/"
            # The first model's location can be wrong. The independent check is authoritative.
            first = SearchAnswer(kind="results", message="", listings=[
                candidate(urls[0], "Lagos, Nigeria"), candidate(urls[1], "Bredell"),
                candidate(urls[2], "Meyerton Central"), candidate(wrong, "Lagos, Nigeria"),
                candidate(category, "Durban Central"),
            ])
            nothing = SearchAnswer(kind="no_results", message="", listings=[])
            all_urls = urls + [wrong, category]
            finder.agent.model = search = ScriptedModel([
                (first, all_urls, []), (nothing, [], []), (nothing, [], []),
                (first, all_urls, []), (nothing, [], []), (nothing, [], []),
            ])
            checked_urls = urls + [wrong]
            verified = ListingLocations(locations=[
                ListingLocation(url=urls[0], location="Durban Central"),
                ListingLocation(url=urls[1], location="Bredell"),
                ListingLocation(url=urls[2], location="Meyerton Central"),
                ListingLocation(url=wrong, location="Lagos, Surulere"),
            ])
            finder.location_agent.model = ScriptedModel([
                (verified, checked_urls, checked_urls), (verified, checked_urls, checked_urls),
            ])
            service = ConversationService(finder, accounts=accounts)
            store = LogStore(database)
            store.set_level("DEBUG")
            handler = SharedLogHandler(store, "bot", poll_seconds=.05)
            logger = logging.getLogger("car_finder.agent")
            old_level, old_propagate = logger.level, logger.propagate
            logger.setLevel(logging.DEBUG)
            logger.propagate = False
            logger.addHandler(handler)
            token = set_log_context(request_id="website:prius", user_id=42)
            try:
                _, question = await service.respond(update(1, "a toyota prius from South Africa"))
                self.assertIn("preferred sites", question.text)
                _, result = await service.respond(update(2, "no"))
                self.assertIn("Found: 3 listings", result.text)
                self.assertTrue(all(url in result.text for url in urls))
                self.assertNotIn(wrong, result.text)
                self.assertNotIn(category, result.text)
                service.finish_delivery(result, delivered=True)
                self.assertEqual(accounts.used_today(42), 1)

                _, retry = await service.respond(update(3, "try again"))
                self.assertIn("Search location: South Africa", retry.text)
                self.assertIn("Found: 3 listings", retry.text)
                self.assertEqual(len(interpreter.inputs), 1)
                retry_prompt = search.inputs[3][-1]["content"]
                self.assertIn('"country_code": "ZA"', retry_prompt)
                self.assertEqual(search.tool_snapshots[3][0].user_location,
                                 {"type": "approximate", "country": "ZA"})
                self.assertIn('"search_only_sites": []', retry_prompt)
                self.assertIn("autotrader.co.za", retry_prompt)
                self.assertIn("cars.co.za", retry_prompt)
                handler.queue.join()
                logs = store.search(request_id="website:prius", limit=200)["logs"]
                screen = [row for row in logs if row["message"] == "Listing candidate screening"]
                decisions = [row for row in logs if row["message"] == "Listing location decision"]
                self.assertTrue(any(row["details"]["reason"] == "marketplace_search_page_not_individual_listing"
                                    for row in screen))
                self.assertTrue(any(row["details"]["reason"] == "wrong_country" for row in decisions))
                self.assertTrue(any(row["details"]["reason"] == "verified" for row in decisions))
                self.assertTrue(any(row["message"] == "Web search action completed" for row in logs))
                self.assertTrue(all(row["details"].get("search_pass") != "[redacted]" for row in screen))
                self.assertIn("Repeating the previous search", [row["message"] for row in logs])
            finally:
                reset_log_context(token)
                logger.removeHandler(handler)
                logger.setLevel(old_level)
                logger.propagate = old_propagate
                handler.close()
