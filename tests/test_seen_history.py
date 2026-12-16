from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from car_finder.accounts import Accounts
from car_finder.agent import CarFinderAgent, ScheduleInterpretation, SearchAnswer
from car_finder.database import Database
from car_finder.delivery import Delivery
from car_finder.listing_history import ListingHistory, MANUAL_HISTORY_DAYS, RECENT_IDENTIFIERS_LIMIT, listing_fingerprints
from car_finder.search_preferences import SearchContext
from car_finder.service import ConversationService
from car_finder.website_store import WebsiteStore
from test_market_search import ScriptedModel, candidate, criteria, market


VIN = "1HGCM82633A000001"
SECOND_VIN = "1HGCM82633A000002"


class SeenHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        environment = patch.dict(os.environ, {"CAR_FINDER_MANUAL_HISTORY_DAYS": str(MANUAL_HISTORY_DAYS)})
        environment.start()
        self.addCleanup(environment.stop)
        self.db = Database(Path(self.tmp.name) / "history.db")
        self.history = ListingHistory(self.db)
        self.finder = CarFinderAgent(self.db.target, "test", database=self.db)

    def test_persists_only_vin_or_fallback_url_for_each_user(self):
        vin_url = "https://dealer.example/car/one"
        missing_vin_url = "https://dealer.example/car/two"
        invalid_vin_url = "https://dealer.example/car/three"
        shown = [{"url": vin_url, "vin": VIN.lower()}, {"url": missing_vin_url},
                 {"url": invalid_vin_url, "vin": "not-a-vin"}]
        self.history.record(1, shown)
        self.history.record(1, shown)
        vins, urls = ListingHistory(self.db).recent_identifiers(1)
        self.assertEqual(vins, [VIN])
        self.assertEqual(set(urls), {missing_vin_url, invalid_vin_url})
        self.assertNotIn(vin_url, urls)
        self.assertEqual(self.history.recent_identifiers(2), ([], []))
        with self.db.transaction() as q:
            rows = q.execute("SELECT kind, identifier FROM customer_delivery_identifiers WHERE user_id=?", (1,)).fetchall()
        self.assertEqual(len(rows), 3)
        self.assertIn(("vin", VIN), {(row["kind"], row["identifier"]) for row in rows})

    def test_manual_history_expires_after_seven_days_and_refreshes_when_shown_again(self):
        shown_at = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
        vin_car = {"url": "https://dealer.example/car/one", "vin": VIN}
        url_car = {"url": "https://dealer.example/car/two"}
        self.history.record(1, [vin_car, url_car], now=shown_at)
        boundary = shown_at + timedelta(days=MANUAL_HISTORY_DAYS)
        just_before = boundary - timedelta(microseconds=1)
        self.assertEqual(self.history.recent_identifiers(1, now=just_before), ([VIN], [url_car["url"]]))
        self.assertTrue(listing_fingerprints(vin_car["url"], VIN) <= self.history.snapshot(1, now=just_before)[0])
        self.assertEqual(self.history.recent_identifiers(1, now=boundary), ([], []))
        self.assertEqual(self.history.snapshot(1, now=boundary)[0], set())

        shown_again = boundary + timedelta(minutes=1)
        self.history.record(1, [vin_car, url_car], now=shown_again)
        self.assertEqual(self.history.recent_identifiers(1, now=shown_again), ([VIN], [url_car["url"]]))
        self.assertTrue(listing_fingerprints(vin_car["url"], VIN) <= self.history.snapshot(1, now=shown_again)[0])
        self.assertEqual(self.history.snapshot(1, now=shown_again + timedelta(days=MANUAL_HISTORY_DAYS))[0], set())

    def test_manual_history_window_can_be_configured(self):
        shown_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
        car = {"url": "https://dealer.example/car/one", "vin": VIN}
        with patch.dict(os.environ, {"CAR_FINDER_MANUAL_HISTORY_DAYS": "30"}):
            history = ListingHistory(self.db)
            history.record(1, [car], now=shown_at)
            self.assertEqual(history.recent_identifiers(1, now=shown_at + timedelta(days=8)), ([VIN], []))
            self.assertEqual(history.recent_identifiers(1, now=shown_at + timedelta(days=30)), ([], []))
        for value in ("0", "-1", "invalid", "999999999"):
            with self.subTest(value=value), patch.dict(os.environ, {"CAR_FINDER_MANUAL_HISTORY_DAYS": value}):
                with self.assertRaisesRegex(ValueError, "CAR_FINDER_MANUAL_HISTORY_DAYS"):
                    ListingHistory(self.db)

    def test_manual_and_scheduled_history_are_isolated_per_customer(self):
        old = datetime(2026, 1, 1, tzinfo=timezone.utc)
        manual = {"url": "https://dealer.example/car/manual", "vin": VIN}
        scheduled = {"url": "https://dealer.example/car/scheduled", "vin": SECOND_VIN}
        self.history.record(1, [manual], now=old)
        self.history.record(1, [scheduled], scheduled=True, now=old)
        self.history.record(2, [scheduled], now=old)
        self.assertEqual(self.history.recent_identifiers(1, now=old), ([VIN], []))
        self.assertEqual(self.history.recent_identifiers(1, scheduled=True, now=old), ([SECOND_VIN], []))
        self.assertEqual(self.history.recent_identifiers(2, now=old), ([SECOND_VIN], []))
        self.assertEqual(self.history.recent_identifiers(2, scheduled=True, now=old), ([], []))
        much_later = old + timedelta(days=365)
        self.assertEqual(self.history.recent_identifiers(1, now=much_later), ([], []))
        self.assertEqual(self.history.recent_identifiers(1, scheduled=True, now=much_later), ([SECOND_VIN], []))
        self.assertTrue(listing_fingerprints(scheduled["url"], SECOND_VIN) <=
                        self.history.snapshot(1, scheduled=True, now=much_later)[0])

    async def test_manual_and_scheduled_searches_do_not_suppress_each_other(self):
        manual = {"url": "https://dealer.example/car/manual", "vin": VIN}
        scheduled = {"url": "https://dealer.example/car/scheduled", "vin": SECOND_VIN}
        self.history.record(1, [manual])
        self.history.record(1, [scheduled], scheduled=True)
        answer = SearchAnswer(kind="results", message="", listings=[
            candidate(manual["url"]).model_copy(update={"vin": VIN}),
            candidate(scheduled["url"]).model_copy(update={"vin": SECOND_VIN}),
        ])
        urls = [manual["url"], scheduled["url"]]
        self.finder.criteria_agent.model = ScriptedModel([(criteria(market()), [], []) for _ in range(2)])
        self.finder.agent.model = search = ScriptedModel([(answer, urls, []) for _ in range(2)])

        manual_reply = await self.finder.run(1, 1, "Find a Toyota RAV4 in Canada")
        scheduled_reply = await self.finder.run(1, 1, "Find a Toyota RAV4 in Canada", session_key="daily")
        self.assertEqual([item["url"] for item in manual_reply.listings], [scheduled["url"]])
        self.assertEqual([item["url"] for item in scheduled_reply.listings], [manual["url"]])
        self.assertIn(VIN, str(search.inputs[0]))
        self.assertNotIn(SECOND_VIN, str(search.inputs[0]))
        self.assertIn(SECOND_VIN, str(search.inputs[1]))
        self.assertNotIn(VIN, str(search.inputs[1]))

    async def test_old_manual_match_reappears_while_old_scheduled_match_stays_excluded(self):
        old = datetime.now(timezone.utc) - timedelta(days=MANUAL_HISTORY_DAYS + 1)
        manual = {"url": "https://dealer.example/car/manual", "vin": VIN}
        scheduled = {"url": "https://dealer.example/car/scheduled", "vin": SECOND_VIN}
        self.history.record(1, [manual], now=old)
        self.history.record(1, [scheduled], scheduled=True, now=old)
        answer = SearchAnswer(kind="results", message="", listings=[
            candidate(manual["url"]).model_copy(update={"vin": VIN}),
            candidate(scheduled["url"]).model_copy(update={"vin": SECOND_VIN}),
        ])
        urls = [manual["url"], scheduled["url"]]
        self.finder.criteria_agent.model = ScriptedModel([(criteria(market()), [], []) for _ in range(2)])
        self.finder.agent.model = search = ScriptedModel([(answer, urls, []) for _ in range(2)])

        manual_reply = await self.finder.run(1, 1, "Find a Toyota RAV4 in Canada")
        scheduled_reply = await self.finder.run(1, 1, "Find a Toyota RAV4 in Canada", session_key="daily")
        self.assertEqual([item["url"] for item in manual_reply.listings], urls)
        self.assertEqual([item["url"] for item in scheduled_reply.listings], [manual["url"]])
        self.assertNotIn(VIN, str(search.inputs[0]))
        self.assertIn(SECOND_VIN, str(search.inputs[1]))

    def test_website_delivery_records_each_search_type_separately(self):
        Accounts(self.db).get_or_create(1, 1)
        store = WebsiteStore(self.db)
        manual = {"url": "https://dealer.example/car/manual", "vin": VIN}
        scheduled = {"url": "https://dealer.example/car/scheduled", "vin": SECOND_VIN}
        store.deliver(1, 123, Delivery("Manual", listings=[manual]))
        self.assertEqual(self.history.recent_identifiers(1), ([VIN], []))
        self.assertEqual(self.history.recent_identifiers(1, scheduled=True), ([], []))
        store.deliver(1, 124, Delivery("Scheduled", listings=[scheduled], scheduled=True))
        self.assertEqual(self.history.recent_identifiers(1), ([VIN], []))
        self.assertEqual(self.history.recent_identifiers(1, scheduled=True), ([SECOND_VIN], []))

    async def test_manual_search_history_is_private_and_excludes_both_vin_and_url(self):
        original_url = "https://old.example/car/a"
        no_vin_url = "https://market.example/car/no-vin"
        self.history.record(1, [{"url": original_url, "vin": VIN}, {"url": no_vin_url}])
        same_car = "https://another.example/car/same-vin"
        fresh = [f"https://market.example/car/fresh-{i}" for i in range(5)]
        listings = [candidate(same_car).model_copy(update={"vin": VIN}), candidate(no_vin_url)] + [
            candidate(url) for url in fresh]
        answer = SearchAnswer(kind="results", message="", listings=listings)
        urls = [item.url for item in listings]
        self.finder.criteria_agent.model = interpreter = ScriptedModel([(criteria(market()), [], []) for _ in range(2)])
        self.finder.agent.model = search = ScriptedModel([(answer, urls, []) for _ in range(2)])

        first = await self.finder.run(1, 1, "Find a Toyota RAV4 in Canada")
        second = await self.finder.run(2, 2, "Find a Toyota RAV4 in Canada")

        self.assertEqual([item["url"] for item in first.listings], fresh)
        self.assertEqual([item["url"] for item in second.listings], urls[:5])
        self.assertIn(VIN, str(search.inputs[0]))
        self.assertIn(no_vin_url, str(search.inputs[0]))
        self.assertNotIn(original_url, str(search.inputs[0]))
        self.assertNotIn(VIN, str(search.inputs[1]))
        self.assertNotIn(no_vin_url, str(search.inputs[1]))
        self.assertNotIn(VIN, str(interpreter.inputs[1]))
        self.assertEqual(len(search.inputs), 2)

    async def test_only_a_bounded_history_goes_to_the_model_but_all_vins_are_checked(self):
        vins = [f"1HGCM82633A{i:06d}" for i in range(RECENT_IDENTIFIERS_LIMIT + 10)]
        self.history.record(1, [{"url": f"https://old.example/car/{i}", "vin": vin}
                                for i, vin in enumerate(vins)])
        recent, fallback = self.history.recent_identifiers(1)
        self.assertEqual(len(recent), RECENT_IDENTIFIERS_LIMIT)
        self.assertEqual(fallback, [])
        omitted = next(vin for vin in vins if vin not in recent)
        old = "https://other.example/car/already-seen"
        fresh = [f"https://market.example/car/new-{i}" for i in range(5)]
        answer = SearchAnswer(kind="results", message="", listings=[
            candidate(old).model_copy(update={"vin": omitted}), *[candidate(url) for url in fresh]])
        self.finder.criteria_agent.model = ScriptedModel([(criteria(market()), [], [])])
        self.finder.agent.model = search = ScriptedModel([(answer, [old, *fresh], [])])
        reply = await self.finder.run(1, 1, "Toyota RAV4 Canada")
        self.assertNotIn(omitted, str(search.inputs[0]))
        self.assertEqual([item["url"] for item in reply.listings], fresh)
        self.assertEqual(len(search.inputs), 1)

    async def test_search_and_interpreter_do_not_replay_long_listing_replies(self):
        place = market()
        context = SearchContext(make="Toyota", model="RAV4", market=place.model_dump(), sites=[],
                                requirements=["2021–2023", "maximum CAD 40,000"])
        self.finder.preferences.save_context(1, context)
        shown_url = "https://market.example/car/shown"
        self.history.record(1, [{"url": shown_url, "vin": VIN}])
        session = self.finder._session(1, 1)
        for index in range(12):
            await session.add_items([
                {"role": "user", "content": f"Previous car request {index}"},
                {"role": "assistant", "content": "Search location: Canada\nHere are the listings I found:\n"
                 + "OLD-LISTING-DETAILS-" * 1000},
            ])
        session.close()
        interpreted = criteria(place, intent="refine_search", latest=False).model_copy(update={
            "requirements": ["2021–2023", "maximum CAD 35,000"]})
        self.finder.criteria_agent.model = interpreter = ScriptedModel([(interpreted, [], [])])
        url = "https://market.example/car/fresh"
        answer = SearchAnswer(kind="results", message="", listings=[candidate(url)])
        self.finder.agent.model = search = ScriptedModel([(answer, [url], [])])
        reply = await self.finder.run(1, 1, "Maximum CAD 35,000 please")
        self.assertEqual(reply.result_count, 1)
        interpreter_input = str(interpreter.inputs[0])
        search_input = str(search.inputs[0])
        self.assertNotIn("OLD-LISTING-DETAILS", interpreter_input)
        self.assertNotIn("OLD-LISTING-DETAILS", search_input)
        self.assertLess(len(interpreter_input), 10000)
        self.assertEqual(len(search.inputs[0]), 1)
        self.assertIn("2021–2023", search_input)
        self.assertIn("maximum CAD 35,000", search_input)
        self.assertIn(VIN, search_input)
        self.assertNotIn(shown_url, search_input)

    async def test_schedule_followup_uses_compact_context_and_preserves_question(self):
        self.finder.preferences.save_context(1, SearchContext(make="Toyota", model="RAV4",
            market=market().model_dump(), requirements=["2021–2023"]))
        session = self.finder._session(1, 1)
        await session.add_items([{"role": "assistant", "content": "Here are the listings I found:\n"
                                  + "OLD-LISTING-DETAILS-" * 1000}])
        session.close()
        question = ScheduleInterpretation(action="clarification", message="What time each day?")
        created = ScheduleInterpretation(action="create", message="", frequency="daily", local_time="07:00",
                                         criteria="Toyota RAV4 2021–2023 in Canada")
        self.finder.schedule_agent.model = schedule = ScriptedModel([(question, [], []), (created, [], [])])
        await self.finder.interpret_schedule(1, 1, "Schedule this search daily")
        result = await self.finder.interpret_schedule(1, 1, "7am")
        self.assertEqual(result.interpretation.local_time, "07:00")
        self.assertIn("What time each day?", str(schedule.inputs[1]))
        self.assertIn("2021–2023", str(schedule.inputs[1]))
        self.assertNotIn("OLD-LISTING-DETAILS", str(schedule.inputs[1]))
        self.assertLess(len(str(schedule.inputs[1])), 10000)

    async def test_only_delivered_listings_are_recorded_and_reset_keeps_history(self):
        Accounts(self.db).get_or_create(1, 1)
        store = WebsiteStore(self.db)
        urls = [f"https://market.example/car/{i}" for i in range(8)]
        answer = SearchAnswer(kind="results", message="", listings=[
            candidate(url).model_copy(update={"vin": VIN if i == 0 else None}) for i, url in enumerate(urls)])
        self.finder.criteria_agent.model = ScriptedModel([(criteria(market()), [], [])])
        self.finder.agent.model = ScriptedModel([(answer, urls, [])])
        reply = await self.finder.run(1, 1, "Toyota RAV4 Canada")
        self.assertEqual(self.history.recent_identifiers(1), ([], []))
        store.deliver(1, 123, Delivery(reply.text, listings=reply.listings))
        vins, no_vin_urls = self.history.recent_identifiers(1)
        self.assertEqual(vins, [VIN])
        self.assertEqual(set(no_vin_urls), set(urls[1:5]))
        self.assertTrue(all(url not in no_vin_urls for url in urls[5:]))
        await self.finder.reset(1, 1)
        self.assertEqual(self.history.recent_identifiers(1), (vins, no_vin_urls))

    async def test_manual_search_with_only_seen_cars_does_not_use_allowance(self):
        accounts = Accounts(self.db)
        accounts.get_or_create(1, 1)
        accounts.save_name(1, "Olu")
        accounts.save_email(1, "olu@example.com")
        old = "https://market.example/car/shown"
        repeated = "https://another.example/car/the-same-vin"
        self.history.record(1, [{"url": old, "vin": VIN}])
        answer = SearchAnswer(kind="results", message="", listings=[
            candidate(repeated).model_copy(update={"vin": VIN})])
        self.finder.criteria_agent.model = ScriptedModel([(criteria(market()), [], [])])
        self.finder.agent.model = ScriptedModel([(answer, [repeated], [])])
        service = ConversationService(self.finder, accounts=accounts)
        update = {"update_id": 75, "message": {"chat": {"id": 1, "type": "private"},
                                                "from": {"id": 1}, "text": "Find a Toyota RAV4 in Canada"}}
        _, reply = await service.respond(update)
        self.assertIn("couldn't find any new matching listings", reply.text)
        self.assertIsNone(reply.reservation_id)
        self.assertEqual(accounts.used_today(1), 0)
        self.assertEqual(self.history.recent_identifiers(1), ([VIN], []))

    async def test_prepared_delivery_removes_newly_seen_items_without_losing_fresh_cars(self):
        accounts = Accounts(self.db)
        accounts.get_or_create(1, 1)
        accounts.get_or_create(2, 2)
        urls = [f"https://market.example/car/{i}" for i in range(5)]
        answer = SearchAnswer(kind="results", message="", listings=[candidate(url) for url in urls])
        self.finder.criteria_agent.model = ScriptedModel([(criteria(market()), [], [])])
        self.finder.agent.model = ScriptedModel([(answer, urls, [])])
        reply = await self.finder.run(1, 1, "Toyota RAV4 Canada")
        self.assertTrue(accounts.reserve_result(1, "request-1"))
        delivery = Delivery("Olu,\n" + reply.text, reservation_id="request-1", listings=reply.listings)
        service = ConversationService(self.finder, accounts=accounts)
        self.history.record(1, [{"url": urls[1]}], scheduled=True)
        self.assertIs(service.check_listing_delivery(1, delivery), delivery)
        self.history.record(1, [{"url": urls[1]}])

        checked = service.check_listing_delivery(1, delivery)
        self.assertEqual([item["url"] for item in checked.listings], [urls[0], *urls[2:]])
        self.assertIn("Found: 4 listings", checked.text)
        self.assertNotIn(urls[1], checked.text)
        self.assertIn("4. 2022 Toyota RAV4", checked.text)
        self.assertEqual(checked.reservation_id, "request-1")
        self.assertIs(service.check_listing_delivery(2, delivery), delivery)

    def test_verified_linked_channels_share_one_persons_identifiers(self):
        accounts = Accounts(self.db)
        accounts.get_or_create(42, 42)
        accounts.save_name(42, "Olu")
        accounts.save_email(42, "olu@example.com")
        store = WebsiteStore(self.db)
        token = store.register("Olu", "olu@example.com", "password-123")
        website_id = store.session(token)["user_id"]
        self.history.record(42, [{"url": "https://dealer.example/car/one", "vin": VIN}])
        self.history.record(42, [{"url": "https://dealer.example/car/two", "vin": SECOND_VIN}], scheduled=True)
        self.assertEqual(self.history.recent_identifiers(website_id), ([], []))
        accounts.mark_verified_email(42, "olu@example.com", channel="telegram")
        accounts.mark_verified_email(website_id, "olu@example.com", channel="website")
        self.assertEqual(self.history.recent_identifiers(website_id), ([VIN], []))
        self.assertEqual(self.history.recent_identifiers(website_id, scheduled=True), ([SECOND_VIN], []))
        self.assertEqual(self.history.recent_identifiers(99), ([], []))


if __name__ == "__main__":
    unittest.main()
