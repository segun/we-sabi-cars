import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from car_finder.accounts import Accounts
from car_finder.agent import AgentReply, CarFinderAgent, SearchAnswer
from car_finder.analytics import RunUsage
from car_finder.database import Database
from car_finder.delivery import Delivery
from car_finder.listing_history import ListingHistory, listing_fingerprints
from car_finder.schedules import Schedules
from car_finder.service import ConversationService, worker
from car_finder.storage import Inbox
from car_finder.telegram import TelegramError
from car_finder.website_store import WebsiteStore
from test_search_preferences import ScriptedModel, interpretation, listing, market


class ScheduledHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "product.db"
        self.db = Database(self.path)
        self.accounts = Accounts(self.db)
        self.accounts.get_or_create(42, 42)
        self.accounts.save_name(42, "Olu")
        self.accounts.save_email(42, "olu@example.com")
        self.accounts.set_plan(42, "tier2_monthly", datetime.now(timezone.utc) + timedelta(days=30))
        self.finder = CarFinderAgent(str(self.path), "test", database=self.db)
        self.history = self.finder.listing_history
        preferences = self.finder.preferences
        preferences.add_location(42, market())
        preferences.set_default_location(42, preferences.locations(42)[0]["location_key"])
        preferences.add_sites(42, ["cars.com"])
        preferences.set_default_sites(42, True)

    def criteria(self):
        self.finder.criteria_agent.model = ScriptedModel([(interpretation(), [], [])])

    def test_url_tracking_parameters_do_not_hide_repeats(self):
        original = "https://www.cars.com/listing?id=42&utm_source=email"
        tracked = "http://cars.com/listing?referrer=search&id=42&gclid=abc"
        different = "https://cars.com/listing?id=43"
        self.assertEqual(listing_fingerprints(original), listing_fingerprints(tracked))
        self.assertNotEqual(listing_fingerprints(original), listing_fingerprints(different))

    async def test_finds_replacements_for_seen_urls_and_vins(self):
        vin = "1VXBR12EXCP901214"
        previous = "https://www.cars.com/vehicledetail/old?utm_source=mail"
        self.history.record(42, [{"url": previous, "vin": vin}], scheduled=True)
        fresh = [f"https://cars.com/vehicledetail/new-{number}" for number in range(5)]
        duplicates = [listing("https://cars.com/vehicledetail/old?utm_campaign=one"),
                      listing("https://cars.com/vehicledetail/other").model_copy(update={"vin": vin})]
        first = SearchAnswer(kind="results", message="", listings=duplicates + [listing(url) for url in fresh])
        first_urls = [item.url for item in first.listings]
        self.criteria()
        self.finder.agent.model = ScriptedModel([(first, first_urls, [])])

        reply = await self.finder.run(42, 42, "Find a Toyota Camry", session_key="daily")
        self.assertEqual(reply.result_count, 5)
        self.assertEqual({item["url"] for item in reply.listings}, set(fresh))
        self.assertNotIn("vehicledetail/old", reply.text)
        self.assertNotIn("vehicledetail/other", reply.text)
        self.assertIn(vin, str(self.finder.agent.model.inputs[0]))
        self.assertNotIn(previous, str(self.finder.agent.model.inputs[0]))

        self.history.record(42, reply.listings, scheduled=True)
        repeated = SearchAnswer(kind="results", message="", listings=[listing(url) for url in fresh])
        self.criteria()
        self.finder.agent.model = ScriptedModel([(repeated, fresh, []) for _ in range(3)])
        again = await self.finder.run(42, 42, "Find a Toyota Camry", session_key="daily")
        self.assertEqual(again.result_count, 0)
        self.assertEqual(again.listings, [])
        self.assertIn("couldn't find any new listings", again.text)
        self.assertTrue(all(url not in again.text for url in fresh))

    async def test_no_new_results_release_search_allowance(self):
        urls = [f"https://cars.com/vehicledetail/{number}" for number in range(5)]
        self.history.record(42, [{"url": url} for url in urls], scheduled=True)
        answer = SearchAnswer(kind="results", message="", listings=[listing(url) for url in urls])
        self.criteria()
        self.finder.agent.model = ScriptedModel([(answer, urls, []) for _ in range(3)])
        service = ConversationService(self.finder, accounts=self.accounts)
        update = {"update_id": 200, "_scheduled": {"schedule_id": "daily", "local_day": "2026-11-23"},
                  "message": {"chat": {"id": 42, "type": "private"}, "from": {"id": 42},
                              "text": "Find a Toyota Camry"}}
        _, delivery = await service.respond(update)
        self.assertIn("couldn't find any new listings", delivery.text)
        self.assertEqual(delivery.listings, [])
        with self.db.transaction() as q:
            self.assertIsNone(q.execute("SELECT request_id FROM result_reservations WHERE request_id=?",
                                        ("telegram:200",)).fetchone())

    async def test_scheduled_search_delivers_fewer_than_five_new_listings_without_repeats(self):
        urls = [f"https://cars.com/vehicledetail/new-{number}" for number in range(3)]
        answer = SearchAnswer(kind="results", message="", listings=[listing(url) for url in urls])
        none = SearchAnswer(kind="no_results", message="", listings=[])
        self.criteria()
        self.finder.agent.model = ScriptedModel([(answer, urls, []), (none, [], []), (none, [], [])])
        service = ConversationService(self.finder, accounts=self.accounts)
        update = {"update_id": 201, "_scheduled": {"schedule_id": "daily", "local_day": "2026-11-23"},
                  "message": {"chat": {"id": 42, "type": "private"}, "from": {"id": 42},
                              "text": "Find a Toyota Camry"}}
        _, delivery = await service.respond(update)
        self.assertIn("Found: 3 listings", delivery.text)
        self.assertEqual(len(delivery.listings), 3)
        self.assertIs(service.check_listing_delivery(42, delivery), delivery)
        service.finish_delivery(delivery, delivered=True)
        self.history.record(42, delivery.listings, scheduled=True)
        self.assertEqual(self.accounts.used_today(42), 1)

        self.criteria()
        self.finder.agent.model = ScriptedModel([(answer, urls, []) for _ in range(3)])
        again = await self.finder.run(42, 42, "Find a Toyota Camry", session_key="daily")
        self.assertEqual(again.result_count, 0)
        self.assertTrue(all(url not in again.text for url in urls))

    async def test_history_is_shared_after_email_link_and_website_delivery_is_recorded(self):
        store = WebsiteStore(self.db)
        token = store.register("Olu", "olu@example.com", "password-123")
        web = store.session(token)["user_id"]
        previous = {"url": "https://cars.com/car/123?utm_source=telegram"}
        self.history.record(42, [previous])
        self.assertEqual(self.history.snapshot(web)[0], set())
        self.accounts.mark_verified_email(42, "olu@example.com", channel="telegram")
        self.accounts.mark_verified_email(web, "olu@example.com", channel="website")
        self.assertTrue(listing_fingerprints(previous["url"]) <= self.history.snapshot(web)[0])
        service = ConversationService(self.finder, accounts=self.accounts)
        self.assertIs(service.delivery_lock(42), service.delivery_lock(web))

        website_listing = {"url": "https://cars.com/car/456", "vin": ""}
        store.deliver(web, 123, Delivery("Found " + website_listing["url"], listings=[website_listing]))
        self.assertTrue(listing_fingerprints(website_listing["url"]) <= self.history.snapshot(42)[0])

    async def test_linked_schedules_share_one_serialized_queue(self):
        inbox = Inbox(self.path)
        self.addCleanup(inbox.close)
        store = WebsiteStore(self.db)
        token = store.register("Olu", "olu@example.com", "password-123")
        web = store.session(token)["user_id"]
        self.accounts.mark_verified_email(42, "olu@example.com", channel="telegram")
        self.accounts.mark_verified_email(web, "olu@example.com", channel="website")
        schedules = Schedules(self.db)
        due = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0) + timedelta(days=1)
        schedules.add(42, 42, "07:00", "Find a Toyota Camry", now=due - timedelta(days=1))
        schedules.add(web, web, "07:00", "Find a Honda Accord", now=due - timedelta(days=1))
        self.assertEqual(schedules.enqueue_due(due), 2)
        with self.db.transaction() as q:
            rows = q.execute("SELECT conversation FROM telegram_inbox WHERE state='pending'").fetchall()
        self.assertEqual([row["conversation"] for row in rows], ["schedule-user:42"] * 2)
        self.assertIsNotNone(inbox.claim())
        self.assertIsNone(inbox.claim())

    async def test_delivery_recheck_suppresses_a_newly_repeated_result(self):
        service = ConversationService(self.finder, accounts=self.accounts)
        listings = [{"url": f"https://cars.com/car/{number}", "vin": ""} for number in range(5)]
        self.assertTrue(self.accounts.reserve_result(42, "telegram:777"))
        delivery = Delivery("\n".join(item["url"] for item in listings), reservation_id="telegram:777",
                            listings=listings, scheduled=True)
        self.history.record(42, [listings[1]], scheduled=True)
        checked = service.check_listing_delivery(42, delivery)
        self.assertEqual(checked.listings, [])
        self.assertIn("couldn't find any new listings", checked.text)
        self.assertFalse(any(item["url"] in checked.text for item in listings))
        with self.db.transaction() as q:
            self.assertIsNone(q.execute("SELECT request_id FROM result_reservations WHERE request_id=?",
                                        ("telegram:777",)).fetchone())

    async def test_failed_telegram_delivery_records_only_parts_actually_sent(self):
        urls = [f"https://cars.com/car/{number}" for number in range(5)]
        refs = [{"url": url, "vin": ""} for url in urls]
        text = "\n".join(("Car details " + "x" * 1500 + "\n" + url) for url in urls)

        class Finder:
            model = "test"
            async def run(self, chat, user, text, **kwargs):
                return AgentReply(result_text, "results", 5, RunUsage(), refs)

        class Bot:
            def __init__(self):
                self.parts = []
            async def typing(self, chat):
                pass
            async def send_message(self, chat, part, *, entities=None, reply_markup=None):
                if self.parts:
                    raise TelegramError("sendMessage", 403)
                self.parts.append((part, {entity["url"] for entity in entities or []}))

        result_text = text
        inbox = Inbox(self.path)
        self.addCleanup(inbox.close)
        inbox.ingest([{"update_id": 500, "message": {"chat": {"id": 42, "type": "private"},
                     "from": {"id": 42}, "text": "Find a Toyota Camry"}}])
        bot = Bot()
        service = ConversationService(Finder(), accounts=self.accounts)
        task = asyncio.create_task(worker(inbox, service, bot))
        try:
            async with asyncio.timeout(5):
                while True:
                    with self.db.transaction() as q:
                        row = q.execute("SELECT state FROM telegram_inbox WHERE update_id=500").fetchone()
                    if row["state"] == "done":
                        break
                    await asyncio.sleep(.02)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(len(bot.parts), 1)
        seen = self.history.snapshot(42)[0]
        delivered_urls = bot.parts[0][1] | {url for url in urls if url in bot.parts[0][0]}
        for url in urls:
            self.assertEqual(bool(listing_fingerprints(url) & seen), url in delivered_urls)
        vins, saved_urls = self.history.recent_identifiers(42)
        self.assertEqual(vins, [])
        self.assertEqual(set(saved_urls), delivered_urls)
        self.assertEqual(self.accounts.used_today(42), 0)

    async def test_telegram_scheduled_delivery_records_only_scheduled_history(self):
        url, vin = "https://cars.com/car/scheduled", "1HGCM82633A000001"

        class Finder:
            model = "test"
            async def run(self, chat, user, text, **kwargs):
                return AgentReply("Found " + url, "results", 1, RunUsage(), [{"url": url, "vin": vin}])

        class Bot:
            async def typing(self, chat):
                pass
            async def send_message(self, chat, text):
                pass

        inbox = Inbox(self.path)
        self.addCleanup(inbox.close)
        inbox.ingest([{"update_id": 501, "_scheduled": {"schedule_id": "daily", "local_day": "2026-11-25"},
                       "message": {"chat": {"id": 42, "type": "private"},
                                   "from": {"id": 42}, "text": "Find a Toyota Camry"}}])
        task = asyncio.create_task(worker(inbox, ConversationService(Finder(), accounts=self.accounts), Bot()))
        try:
            async with asyncio.timeout(5):
                while True:
                    with self.db.transaction() as q:
                        row = q.execute("SELECT state FROM telegram_inbox WHERE update_id=501").fetchone()
                    if row["state"] == "done":
                        break
                    await asyncio.sleep(.02)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.history.recent_identifiers(42), ([], []))
        self.assertEqual(self.history.recent_identifiers(42, scheduled=True), ([vin], []))


if __name__ == "__main__":
    unittest.main()
